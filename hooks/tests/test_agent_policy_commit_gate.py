"""agent_policy_gates commit gate: a repo's `commit_checks` run on what `git commit` records.

Driven through stdin like the harness. The check is a stub script that fails when
the judged content contains BAD, so the test covers the gate, not any one tool.
"""
import json
import subprocess
import sys
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "agent_policy_gates.py"
CHECK = """import subprocess, sys
staged = "--staged" in sys.argv
out = subprocess.run(["git", "diff"] + (["--cached"] if staged else ["HEAD"]),
                     capture_output=True, text=True).stdout
sys.exit(1 if "BAD" in out else 0)
"""


def _git(repo, *args):
    # an inherited stdin handle can be invalid (a resumed app shell): WinError 6 in DuplicateHandle
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, stdin=subprocess.DEVNULL)


def _hook(repo, command):
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(repo),
             "tool_input": {"command": command}}
    r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(event),
                       capture_output=True, text=True)
    return '"decision"' in r.stdout


def _repo(tmp_path):
    repo = tmp_path / "r"
    (repo / ".github").mkdir(parents=True)
    (repo / "check.py").write_text(CHECK)
    (repo / ".github" / "agent-policy.json").write_text(json.dumps(
        {"commit_checks": [["python", "check.py", "--staged"]]}))
    (repo / "a.txt").write_text("ok\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    return repo


def test_staged_bad_change_blocks_commit(tmp_path):
    repo = _repo(tmp_path)
    (repo / "a.txt").write_text("BAD\n")
    _git(repo, "add", "a.txt")
    assert _hook(repo, 'git commit -m "x"')


def test_clean_staged_change_is_allowed(tmp_path):
    repo = _repo(tmp_path)
    (repo / "a.txt").write_text("fine\n")
    _git(repo, "add", "a.txt")
    assert not _hook(repo, 'git commit -m "x"')


def test_commit_all_judges_the_working_tree(tmp_path):
    repo = _repo(tmp_path)
    (repo / "a.txt").write_text("BAD\n")  # not staged: only -a records it
    assert not _hook(repo, 'git commit -m "x"')
    assert _hook(repo, 'git commit -am "x"')


def _gates():
    import importlib.util
    spec = importlib.util.spec_from_file_location("agent_policy_gates", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_commit_parsing_review_cases(tmp_path):
    g = _gates()
    inv = lambda c: [(str(t), w) for t, w in g.commit_invocations(c, tmp_path)]  # noqa: E731
    here = str(tmp_path)
    assert inv('git commit -m "x"') == [(here, False)]
    assert inv('git -C "my dir" commit -m x') == [(str(tmp_path / "my dir"), False)]
    assert inv("git --no-pager commit -m x") == [(here, False)]
    assert inv("git -c a=b -C p commit -m x") == [(str(tmp_path / "p"), False)]
    assert inv("git commit f.py -m x") == [(here, True)]      # pathspec records the working tree
    assert inv("git commit -i f.py -m x") == [(here, True)]
    assert inv("git commit -o f.py -m x") == [(here, True)]
    assert inv("git commit -am x") == [(here, True)]
    assert inv("git commit --all -m x") == [(here, True)]
    assert inv('git commit -m "use -a flag"') == [(here, False)]  # -a inside the message is text
    assert inv("git commit -F msg.txt") == [(here, False)]
    assert inv("git commit --dry-run -m x") == []
    assert inv('echo "run git commit later"') == []
    assert inv("git commit-tree HEAD^{tree}") == []
    assert inv("cd x && git commit -m y") == [(str(tmp_path / "x"), False)]
    # review round 2
    assert inv("git add x\ngit commit -m y") == [(here, False)]           # newline separates
    assert inv("git -C C:\\repo\\sub commit -m y") == [(str(Path("C:/repo/sub")), False)]  # not "reposub"
    assert inv("git commit -m x 2>&1") == [(here, False)]                  # redirection is not a path
    assert inv("git commit -m x > out.txt") == [(here, False)]
    assert inv("cd sub; git commit -m y") == [(str(tmp_path / "sub"), False)]
    assert inv("Set-Location sub; git commit -m y") == [(str(tmp_path / "sub"), False)]
    assert inv("env GIT_EDITOR=true git commit -m y") == [(here, False)]
    assert inv("VAR=x git commit -m y") == [(here, False)]


def test_commit_inside_a_shell_string_or_alias_is_seen(tmp_path):
    """PROBLEMS.md 2026-09-26 14:40: a commit handed to a shell as a string, or
    spelled through a git alias, skipped the commit checks."""
    g = _gates()
    inv = lambda c, base=tmp_path: [(str(t), w) for t, w in g.commit_invocations(c, base)]  # noqa: E731
    here = str(tmp_path)
    assert inv("bash -c 'git commit -m x'") == [(here, False)]
    assert inv('sh -c "cd sub && git commit -am x"') == [(str(tmp_path / "sub"), True)]
    assert inv('powershell -Command "git commit -m x"') == [(here, False)]
    assert inv("bash -c 'git status'") == []
    assert inv("bash -x -c 'git commit -m x'") == [(here, False)]          # review: flags before -c
    assert inv("sh -ce 'git commit -m x'") == [(here, False)]
    assert inv("bash --norc -o pipefail -c 'git commit -m x'") == [(here, False)]
    assert inv("bash script.sh") == []
    repo = _repo(tmp_path)
    _git(repo, "config", "alias.ci", "commit -a")
    _git(repo, "config", "alias.sci", "!git commit")
    assert inv("git ci -m x", repo) == [(str(repo), True)]
    assert inv("git sci -m x", repo) == [(str(repo), False)]
    assert inv("git st", repo) == []
    (repo / "a.txt").write_text("BAD\n")
    _git(repo, "add", "a.txt")
    assert _hook(repo, "bash -c 'git commit -m x'")
    assert _hook(repo, "git sci -m x")


def test_variable_target_judges_the_named_repo_not_the_cwd(tmp_path):
    """2026-10-04: `$r='...'; git -C $r commit` from inside a policy repo ran that
    repo's checks (38 C++ functions) against a commit made in another repo."""
    policy_repo = _repo(tmp_path)
    (policy_repo / "a.txt").write_text("BAD\n")
    _git(policy_repo, "add", "a.txt")
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    other_ps = str(other).replace("/", "\\")
    assert not _hook(policy_repo, f"$r='{other_ps}'; git -C $r add x; git -C $r commit -m y")
    assert not _hook(policy_repo, f'$r = "{other_ps}"\ngit -C "$r" commit -m y')
    assert not _hook(policy_repo, f"r={other.as_posix()}; cd \"$r\" && git commit -m y")
    # the same spellings still judge the policy repo when they name it
    pr = str(policy_repo)
    assert _hook(other, f"$r='{pr}'; git -C $r commit -m y")
    assert _hook(other, f"r={policy_repo.as_posix()}; git -C ${{r}} commit -m y")


def test_unresolved_target_is_not_guessed(tmp_path):
    g = _gates()
    assert g.commit_invocations("git -C $unknown commit -m y", tmp_path) == [(None, False)]
    assert g.commit_invocations("cd $env:X; git commit -m y", tmp_path) == [(None, False)]
    repo = _repo(tmp_path)
    assert _hook(repo, "git -C $unknown commit -m y")  # cannot tell the repo: blocks, not a pass


def test_non_commit_commands_are_untouched(tmp_path):
    repo = _repo(tmp_path)
    (repo / "a.txt").write_text("BAD\n")
    _git(repo, "add", "a.txt")
    assert not _hook(repo, "git status")
    assert not _hook(repo, "git commit-tree HEAD^{tree}")


ALIAS_UNDER_BAD_STDIN = """import ctypes, importlib.util, sys
ctypes.windll.kernel32.SetStdHandle(-10, ctypes.c_void_p(0x1234))
spec = importlib.util.spec_from_file_location("g", sys.argv[1])
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
print([(str(t), w) for t, w in g.commit_invocations("git sci -m x", g.Path(sys.argv[2]))])
"""


def test_alias_is_read_when_the_inherited_stdin_is_invalid(tmp_path):
    """A resumed app shell hands child processes a dead stdin handle; git spawned without
    stdin=DEVNULL then raised WinError 6 and the alias read as absent: the commit went unchecked."""
    if sys.platform != "win32":
        return
    repo = _repo(tmp_path)
    _git(repo, "config", "alias.sci", "!git commit")
    out = subprocess.run([sys.executable, "-c", ALIAS_UNDER_BAD_STDIN, str(HOOK), str(repo)],
                         capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert out.stdout.strip() == str([(str(repo), False)]), out.stdout + out.stderr

# publish-bypass-guard: threat model and residual risk

`hooks/publish-bypass-guard.py` blocks Bash and PowerShell commands that would publish to GitHub
without the global pre-push leak scan (`git config --global core.hooksPath` ->
`pre-push` -> `pre-push-public-repo-scan.py`). The route table and the approval rule live in the
hook docstring.

## What it is for

The guard catches agent mistakes and accidental routes: a `--no-verify` added to get past a slow
hook, a repo whose `core.hooksPath=.githooks` silently replaced the global hooks, a `gh repo edit
--visibility public`, a release upload, an API write. It reads commands as operations after shell
escape removal (bash backslashes, PowerShell backticks) and decodes `-EncodedCommand`.

It does not stop deliberate masking. Text matching cannot win against an adversary; this is the
same stance as `human-confirmation-guard`.

## Repo-local hooks

A repo that sets `core.hooksPath` to its own folder passes only when its `pre-push` is
byte-identical (after CRLF -> LF) to [`hooks/pre-push-chain.sh`](../hooks/pre-push-chain.sh), or
to the global `pre-push` itself. Copy the chain file unchanged; it runs the global pre-push and
refuses the push when the global hook is missing. Any edit, even a comment or an extra `exit`,
makes the push block: deciding "does this script call the scan" by parsing shell was bypassable.

## Who gives the semantic verdict

The pattern check runs first and always. Then one reviewer reads the whole push, in this order:

1. Claude, every configured account.
2. An open model on your own server, when no Claude account gave a verdict. The command and the model
   name live in `own_model` of the private fallback file; without them the step is skipped.
3. Gemini, only when your own model did not start: not configured or not reachable. Its timeout, unclear
   or incomplete answer is not taken to Gemini. The command must flush every reply line.

A BLOCK is final. An error, a timeout or an unclear reply is "no verdict" and the push is refused.
The own model reads the push in pieces of 20 000 characters, the size it was measured with (2026-12-22:
41 of 41 clean pieces passed, 48 of 48 planted leaks of 12 kinds were blocked).
Each piece repeats the last 1 000 characters of the one before it, so a value up to that length is seen
whole; the pattern check reads the whole text. Every piece needs its own SAFE; a
cut answer, another model or a full context window counts as no verdict.

Record numbers of the public news feed (`n-` and 10 hex digits) that a published commit under this push
already holds are shown to the reviewer as `<published-id>`. The lookup asks only commits reachable from what
the push target advertises. A new number, a longer value and a failed lookup are shown as they are. The
pattern check reads the original text.

In pushes to our public news feed alone (owner 2026-12-24 and 2026-12-25) the reviewer gets a note, `NEWS_FEED_NOTE`: a source link
to a document on Google Docs, Notion, Feishu or Lark, the bare words "@gmail.com" with no mailbox name, and the promo codes
listed in `published_promo_codes` of the private fallback file are not leaks. The number of a news item, `n-` and 10 hex digits, is shown as `<news-id>` when the pushed commit has the
file `news/items/<number>.json`; any other number stays visible. Nothing else is replaced; other repositories do not
get the note, and the pattern check does not know about it. Limit: a link to a document of ours whose address names
nobody looks the same as a stranger's, and so does a random value typed in the place of a document number.

The reviewer is told that the diff may be one piece of a longer push, cut at any place, and that broken syntax
alone is not a leak; a leak inside broken or cut text is still blocked. Measured 2026-12-23 with the own model: a clean piece refused for "malformed JSON" passed, and
6 of 6 planted leaks (mail and phone, database URL, home path, a cloud key and a password inside broken
JSON, a token cut at the end) were blocked.

## Not covered (residual risk)

- Only the own model reads pieces that overlap. Claude and Gemini get chunks of 120 000 characters cut at line
  ends without an overlap, so in a single longer line a value on the cut reaches them in two halves. The
  pattern check still reads the whole text.
- Interpreters and script files: `python -c` that assembles the command from string pieces,
  `node -e`, `bash x.sh`, a script written to disk and run in a later call.
- Other publishing surfaces: issues and comments (`gh issue create`, `gh pr comment`), GitHub
  Pages, wikis, package registries, non-GitHub hosts.
- Environment carried in from outside the command, such as a shell profile.

The backstop for secrets is GitHub's server-side secret-scanning push protection on the public
repositories. The pre-push leak scan stays the only check for private names and personal data, so
every route above that skips it is blocked unless the owner names the action in chat.

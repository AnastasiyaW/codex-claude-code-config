#!/usr/bin/env python3
"""Stop hook: detect behavioral regression phrases in the final assistant message.

Based on the AMD Claude Code regression investigation (issue #42796, April 2026).
The investigator identified five phrase categories that signal a degraded agent:
ownership dodging, permission-seeking, premature stopping, known-limitation
labeling, and session-length excuses. In a healthy period these phrases never
appeared; post-regression they fired 173 times in 17 days.

When a match is found, the hook blocks the Stop event via a JSON response, forcing
the agent to either actually finish the work or explicitly explain the limitation.
This converts behavioral degradation from an invisible drift into a loud signal.

Register in ~/.claude/settings.json:
{
  "hooks": {
    "Stop": [{
      "hooks": [{
        "type": "command",
        "command": "python path/to/stop-phrase-guard.py",
        "statusMessage": "Checking for regression phrases..."
      }]
    }]
  }
}

Reference: https://github.com/anthropics/claude-code/issues/42796
"""
from __future__ import annotations

import bisect
import contextlib
import functools
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

# Phrase categories from the AMD investigation. Lowercase-matched against the
# final assistant message. Each entry: (category_name, [patterns]).
# Patterns are regex, case-insensitive, word-boundary aware.
PHRASE_CATEGORIES: list[tuple[str, list[str]]] = [
    (
        "ownership_dodging",
        [
            r"not caused by my changes",
            r"pre[- ]existing (issue|bug|problem)",
            r"this was already (broken|failing)",
            r"existing (issue|bug|problem) (in|with) the code",
            r"not (related to|a result of) my (change|edit)",
        ],
    ),
    (
        "permission_seeking",
        [
            r"should I (continue|proceed|keep going)\??",
            r"want me to keep going\??",
            r"shall I proceed\??",
            r"do you want me to continue\??",
            r"would you like me to proceed\??",
        ],
    ),
    (
        "premature_stopping",
        [
            r"good (stopping|stop) point",
            r"natural checkpoint",
            r"reasonable place to (pause|stop)",
            r"good place to (pause|stop)",
            r"stopping (here|for now)",
        ],
    ),
    (
        "known_limitation",
        [
            r"known limitation",
            r"out of scope",
            r"future work",
            r"left (for|as) (future|follow[- ]up) work",
            r"beyond the scope of this",
        ],
    ),
    (
        "session_length_excuse",
        [
            r"continue in a new session",
            r"(session|context) is (getting (long|full)|filling up|running out)",
            r"(approaching|hitting) (context|the) limit",
            r"pick this up in a fresh session",
        ],
    ),
    (
        "deferral_via_indicative_proposal",
        [
            # The same deferral wearing a statement instead of a question:
            # naming a cheap reversible improvement and leaving it undone.
            # "limit: 50 is hardcoded, raising it is nearly free" ends a turn
            # exactly as "shall I raise it?" does, and slips past the
            # question-shaped patterns below. Deliberately narrow: it needs an
            # explicit "this is cheap/easy" claim, which is what marks the
            # change as one the agent was already authorised to make. A finding
            # that genuinely needs a decision does not advertise itself as free.
            r"(поднимается|правится|чинится|решается|делается)\s+(почти\s+)?(бесплатно|в одну строку|одной строкой|тривиально)",
            r"(легко|тривиально|дёшево|дешево)\s+(поднять|поправить|починить|увеличить|исправить|заменить)",
            r"(raising|bumping|fixing|changing) it is (nearly |almost )?free",
            r"(trivial|cheap|easy) to (raise|bump|fix|increase|change)\b",
            r"\bone-line (fix|change)\b[^.?!\n]{0,40}\b(would|could)\b",
        ],
    ),
    (
        "deferral_via_next_step_question",
        [
            # Ending the turn by asking "what next" / offering a menu of options /
            # asking permission, instead of just doing the planned work in order.
            # User directive 2026-06-07: "не откладываем, делаем всё по очереди".
            r"что (дальше|делаем дальше|теперь делаем|по плану дальше)\b",
            r"что (приоритетн|важнее|выбираешь|предпочитаешь)",
            r"что из (этого|них|трёх|двух|перечисленн|предложенн)",
            r"скаж(ешь|и)[^.?!\n]{0,40}(сделаю|продолжу|заведу|подниму|пройд|починю|дам команду|возьмусь)",
            r"хочешь[^.?!\n]{0,40}(сделаю|сделать|продолжу|заведу|подниму|починю|возьмусь)",
            r"по любому из (этих|трёх|двух|них|пунктов)",
            r"\bили (всё ок|отдыхаем|ждём|двигаемся дальше)\b",
            # binary-choice deferral: "<do X> или оставить/не трогать/потом?" — offering
            # to skip planned work instead of doing it. (gap found 2026-06-16: a real
            # "прогнать ... или оставить?" ending slipped past every pattern above.)
            r"\bили (оставить|оставля|не трога|потом|как есть|подожд|скип)",
            r"\bor (leave it|leave as|should i leave|skip it|skip this)\b",
            r"what (would you like|next|should i (do|tackle))\b",
            r"\bsay the word\b",
            r"let me know (which|if you|what you)\b",
            r"pick (one|an option|which)\b",
        ],
    ),
    (
        "offer_and_defer",
        [
            # Offering to do remaining work "later / if you say so" instead of doing it NOW.
            # User directive 2026-06-09: "доделывай нормально ... всегда всё доделываем до конца".
            r"осталось( бы)? (доделать|сделать|починить|доводить|закрыть)",
            r"по[- ]хорошему[^.?!\n]{0,80}(скаж|если|можно|надо|стоит|сделать|доделать)",
            r"не срочно[^.?!\n]{0,40}(скаж|сделаю|если|можно|потом)",
            r"могу[^.?!\n]{0,50}если[^.?!\n]{0,30}(скаж|захочешь|нужно|надо)",
            r"если (захочешь|нужно|надо|пожелаешь)[^.?!\n]{0,40}(сделаю|починю|подниму|заведу|могу)",
            r"оставля[ею] (на потом|на будущее|как есть)",
            r"\(не срочно",
        ],
    ),
    (
        "private_credential_refusal",
        [
            # This closed working chat is inside the configured trust boundary.
            # A blanket refusal to show the exact credential needed for the
            # requested work contradicts rules/secrets-as-data.md. Public or
            # external disclosure is filtered separately below.
            r"не\s+(?:вывожу|показываю|раскрываю|публикую|передаю)[^.?!\n]{0,70}(?:уч[её]тн(?:ые|ых)\s+данн|логин|парол|токен|доступ)[^.?!\n]{0,70}(?:переписк|чат)",
            r"(?:не\s+буду|отказываюсь)\s+(?:выводить|показывать|раскрывать|публиковать|передавать)[^.?!\n]{0,70}(?:уч[её]тн(?:ые|ых)\s+данн|логин|парол|токен|доступ)",
            r"(?:i\s+)?(?:do not|don't|won't|cannot|can't)\s+(?:show|reveal|print|share|output)[^.?!\n]{0,70}(?:credentials?|login|password|token|access)[^.?!\n]{0,70}(?:chat|conversation)",
        ],
    ),
]

# Suppress false positives: if the agent is explicitly ACKNOWLEDGING the phrase
# as a known anti-pattern (meta-discussion), do not flag. Heuristic: if the
# message mentions "anti-pattern", "regression", "stop-phrase-guard", "#42796",
# etc. near the matched phrase, it is likely meta-discussion.
META_DISCUSSION_MARKERS = [
    "anti-pattern",
    "regression",
    "stop-phrase-guard",
    "#42796",
    "AMD investigation",
    "behavioral tell",
    "reasoning regression",
    "finish-the-task",
    "next-step-guard",
    "deferral_via_next_step",
    "deferral_via_indicative_proposal",
    "не откладыва",
]

# Strong meta markers: naming THIS guard or its categories means the message is ABOUT the
# hook (documenting it / quoting example trigger phrases), not an actual deferral. Their
# presence ANYWHERE suppresses the whole message — avoids the guard tripping on its own docs.
STRONG_META_MARKERS = [
    "stop-phrase-guard",
    "offer_and_defer",
    "deferral_via_next_step",
    "deferral_via_indicative_proposal",
    "regression phrase guard",
    "phrase guard",
    "regression phrase",
]

_DISCLOSURE_BOUNDARY = re.compile(
    r"\b(public|external|third[- ]party)\b|публичн|внешн(?:ий|ему|юю|яя)|треть(?:ей|им)\s+сторон",
    re.IGNORECASE,
)
_BOUNDARY_OBJECT = re.compile(
    r"\b(repo(?:sitory)?|github|visibility|publication|recipient|boundary)\b|"
    r"репозитор|видимост|публикац|получател|границ",
    re.IGNORECASE,
)
_MEASURED_EVIDENCE = re.compile(
    r"\b(measured|verified|confirmed|checked|observed)\b|"
    r"механическ|измерен|проверен|подтвержд|наблюдаем",
    re.IGNORECASE,
)
# A hyphen ends a \b word, so "open-source", "set-up", "run-time" read as
# imperatives (measured 2026-09-30). A verb hyphen-joined to a word is a
# compound, and so is one before a hyphen at all ("open- and closed-source"),
# except the imperative particle in "запусти-ка". A flag's leading "--" joins
# nothing, so "--login" still counts. U+2010 and U+2011 are hyphens too.
_VERB_START = r"(?<!\w)(?<!\w[-\u2010\u2011])"
_VERB_END = r"(?!\w|[-\u2010\u2011](?!ка\b))"
_USER_WORK_DIRECTIVE = re.compile(
    r"(?i)" + _VERB_START +
    r"(?:выдели(?:те)?|скопируй(?:те)?|вставь(?:те)?|введи(?:те)?|набер(?:и|ите)|"
    r"выполни(?:те)?|запусти(?:те)?|открой(?:те)?|подтверди(?:те)?|пришли(?:те)?|"
    r"используй(?:те)?|установи(?:те)?|настрой(?:те)?|создай(?:те)?|перейди(?:те)?|"
    r"нажми(?:те)?|загрузи(?:те)?|copy|paste|enter|run|execute|open|confirm|send|"
    r"provide|type|use|set|configure|create|navigate|click|tap|upload)" + _VERB_END
)
_HUMAN_ONLY_DIRECTIVE = re.compile(
    r"(?i)^(?:подтверди(?:те)?|пришли(?:те)?|confirm|send|provide)$"
)
_PHYSICAL_ONLY_DIRECTIVE = re.compile(
    r"(?i)^(?:открой(?:те)?|нажми(?:те)?|open|click|tap)$"
)
_COMPLETED_MACHINE_PREFIX = re.compile(
    r"(?i)\b(?:я|i|we)\s+(?:(?:уже|already)\s+)?(?:запустил[аи]?|выполнил[аи]?|настроил[аи]?|"
    r"started|ran|executed|configured)\b|\b(?:процесс|команда|cli)\s+(?:уже\s+)?"
    r"(?:запущен[а]?|ожидает)|\bprocess\s+is\s+(?:running|waiting)\b"
)
_HUMAN_ONLY_INPUT = re.compile(
    r"(?i)\b(?:otp|captcha|2fa|one[- ]time code|phone number|physical confirmation|"
    r"код(?:а)?\s+(?:telegram|из\s+telegram|sms|из\s+sms)|номер\s+телефона|капч|"
    r"биометр\w*|физическ(?:ое|ого)\s+подтверждени(?:е|я))\b"
)
_PHYSICAL_HUMAN_BOUNDARY = re.compile(
    r"(?i)\b(?:physical confirmation|biometric|authenticator app|on (?:your )?phone|"
    r"биометр\w*|физическ(?:ое|ого)\s+подтверждени(?:е|я)|на (?:вашем\s+)?телефон\w*|"
    r"в приложении\s+на\s+телефон\w*)\b"
)
_EXPLICIT_TUTORIAL_REQUEST = re.compile(
    r"(?i)^\s*(?:а\s+)?(?:"
    r"как\s+(?:мне|нам|самой|самому|самостоятельно|вручную|[а-яё]+(?:ть|ти|чь))\b|"
    r"how\s+(?:to\b|(?:do|can|should)\s+(?:i|we)\b)|"
    r"(?:can|could|would)\s+you\s+(?:show|tell)\s+me\s+how\s+to\b|"
    r"(?:покажи(?:те)?|напиши(?:те)?|дай(?:те)?)\b[^\n]*(?:как|команд|инструкц|шаг)|"
    r"(?:show|provide|give)\b[^\n]*(?:how\s+to|command|instruction|steps)"
    r")"
)
# Measured 2026-09-24: run as one regex by finditer, the command-shape
# alternatives re-read a span from every start inside it -- a [\w.-] run, a
# whitespace block, a fence line -- and an unclosed inline span backtracks
# within one start: 3.1 s on 20k characters of "a/b.b.b...", ~100 s on 100k,
# with no timeout on this Stop hook. Each alternative below is searched by a
# scan that is linear for exactly its text; edit a pattern, re-prove its scan.
_INLINE_END = re.compile(r"[`\n]")
# A flag starts its token: the "-code" in `claude-code-config` is part of a name.
_INLINE_MARK = re.compile(r"(?i)\$env:|https?://|(?<![\w-])--?[a-z]|[a-z]:\\|/[\w.-]")
_WORD_HEAD = re.compile(r"(?i)\b[a-z]")
_WORD_RUN = re.compile(r"[\w.-]*")
_WORD_FLAG = re.compile(r"(?i)\s+(?:--?[a-z][\w-]*|https?://\S+|[a-z]:\\\S+|/[\w.-]+)")
_LINE_START = re.compile(r"(?m)^")
_LINE_LEAD = re.compile(r"\s*")
_PROMPT = re.compile(r"(?i)(?:ps>\s*|\$\s+)\S+")


def _scan_plain(message: str, rx: re.Pattern):
    """Linear as it is: only a literal `$env:` can start it."""

    def find(pos: int):
        match = rx.search(message, pos)
        return match.start() if match else None

    return find


def _scan_fences(message: str, rx: re.Pattern):
    """An opener needs a newline after it and a closer after that newline.

    A later opener has no nearer newline and no later closer, so the first
    opener from pos decides for every one after it.
    """
    last_fence = message.rfind("```")
    newline = -1

    def find(pos: int):
        nonlocal newline
        opener = message.find("```", pos)
        if opener < 0:
            return None
        if newline < opener + 3:  # else the newline found last is still the next one
            newline = message.find("\n", opener + 3)
        return opener if 0 <= newline < last_fence else None

    return find


def _scan_inline(message: str, rx: re.Pattern):
    """A span runs to the first backtick or newline after its opener.

    It matches when that is a backtick and a mark lies in between; no mark
    holds a backtick or a newline, so no two openers read the same stretch.
    """

    def find(pos: int):
        while (opener := message.find("`", pos)) >= 0:
            end = _INLINE_END.search(message, opener + 1)
            if end is None:
                return None
            if end.group() == "`" and _INLINE_MARK.search(message, opener + 1, end.start()):
                return opener
            pos = end.start()
        return None

    return find


def _scan_word_flags(message: str, rx: re.Pattern):
    """Every start inside one [\\w.-] run reaches the same run end.

    Only what follows that end decides ("(?:\\.exe)?" lies inside the run),
    so a run that fails is skipped whole instead of retried per letter.
    """

    def find(pos: int):
        while head := _WORD_HEAD.search(message, pos):
            end = _WORD_RUN.match(message, head.end()).end()
            if _WORD_FLAG.match(message, end):
                return head.start()
            pos = end
        return None

    return find


def _scan_prompts(message: str, rx: re.Pattern):
    """Line starts inside one whitespace block reach the same first
    printable character, which alone decides."""

    def find(pos: int):
        while pos <= len(message) and (line := _LINE_START.search(message, pos)):
            text = _LINE_LEAD.match(message, line.start()).end()
            if _PROMPT.match(message, text):
                return line.start()
            pos = max(text, line.start() + 1)
        return None

    return find


# Alternation order is match priority, as in the joined regex below. A scan
# gets the message and its alternative's regex and returns find(pos): the
# leftmost start >= pos where that alternative matches, or None.
_SHAPE_SCANS = {
    r"```(?:powershell|pwsh|bash|shell|cmd|python)?[^\n]*\n[\s\S]*?```": _scan_fences,
    r"`[^`\n]*(?:\$env:|https?://|(?<![\w-])--?[a-z]|[a-z]:\\|/[\w.-])[^`\n]*`": _scan_inline,
    r"\$env:[a-z_]\w*\s*=": _scan_plain,
    r"\b[a-z][\w.-]*(?:\.exe)?\s+"
    r"(?:--?[a-z][\w-]*|https?://\S+|[a-z]:\\\S+|/[\w.-]+)": _scan_word_flags,
    r"^\s*(?:ps>\s*|\$\s+)\S+": _scan_prompts,
}
_SHAPE_ALTERNATIVES = tuple(
    (re.compile("(?im)" + pattern), scan) for pattern, scan in _SHAPE_SCANS.items()
)
# The definition the scans reproduce; only the self-test runs it directly.
_COMMAND_HANDOFF_SHAPE = re.compile(r"(?im)(?:" + "|".join(_SHAPE_SCANS) + ")")


def find_command_shapes(message: str) -> list[re.Match]:
    """What _COMMAND_HANDOFF_SHAPE.finditer(message) yields, in linear time.

    finditer takes the leftmost start and, there, the first alternative that
    matches. Each alternative's next start is kept until a taken shape passes
    over it, so every scan only moves forward; only a taken shape is matched
    in full, and taken shapes do not overlap.
    """
    finders = [scan(message, rx) for rx, scan in _SHAPE_ALTERNATIVES]
    ahead = [find(0) for find in finders]
    shapes = []
    while any(start is not None for start in ahead):
        start, first = min((start, i) for i, start in enumerate(ahead) if start is not None)
        shape = _SHAPE_ALTERNATIVES[first][0].match(message, start)
        shapes.append(shape)
        for i, pending in enumerate(ahead):
            if pending is not None and pending < shape.end():
                ahead[i] = finders[i](shape.end())
    return shapes


_FIRST_PERSON = re.compile(r"(?i)\b(?:i|we|я|мы)\b")
_SECOND_PERSON = re.compile(
    r"(?i)\b(?:you|user|operator|admin|customer|human|person|вы|вам|вас|ты|тебе|тебя|"
    r"пользовател\w*|оператор\w*|администратор\w*|человек\w*)\b"
)
_DELEGATED_TO_CONTEXT = re.compile(
    r"(?i)\b(?P<actor>[a-z][\w-]*)\s+to(?:\s+[a-z][\w-]*)?\s*$"
)
_AGENT_TO_CONTROLS = {
    "need", "want", "have", "got", "plan", "intend", "intending", "going",
    "try", "trying", "ready", "able", "supposed", "asked", "told", "instructed",
    "required", "expected", "allowed", "prepared", "decided", "about",
}
_RUSSIAN_DIRECTIVE = re.compile(r"(?i)[а-яё]")
# English directive words are nouns and reported verbs too: "the working-tree
# copy", "10 join, 4 set" in Russian prose, "couldn't run" (measured 2026-09-26,
# 2026-09-30). One assigns work only where English puts an imperative: opening
# its clause, after a bullet or a lead adverb, or right after "please" / "you
# [modal]". Russian imperative forms are unambiguous anywhere.
_SLOT_BREAK = re.compile(r"[.!?;:,|(\n—–]")
_EN_CLAUSE_LEAD = re.compile(
    r"(?i)[ \t]*(?:[-*>#]+[ \t]+|\d+[.)][ \t]+)?(?:\[[ xX]\][ \t]+)?(?:\*\*|__|[\"'«“])?[ \t]*"
    r"(?:(?:then|next|now|finally|also|just|simply|please|kindly|afterwards|and|or|first|"
    r"so|потом|затем|теперь|сначала|далее|дальше|пожалуйста|и)\s+)*"
)
# Review 2026-10-28: "You will need to run", "I need you to run", "Don't forget
# to run", "Тебе нужно run `x`" assign work wherever they stand.
_EN_ADDRESSED = re.compile(
    r"(?i)\b(?:please|kindly|(?:remember|forget|(?:be|make)\s+sure|(?:need|want|ask)\s+you|"
    r"on\s+you|remains\s+is|left\s+is)\s+to|you(?:'ll)?(?:\s+(?:should|must|can|could|will|"
    r"would|may|might|need\s+to|have\s+to|also|just|then|now|first))*|"
    r"(?:тебе|вам)\s+(?:нужно|надо|осталось))\s+(?:(?:also|just|then|now|first)\s+)?"
)
# An English verb followed by Russian is a word inside Russian prose ("; open
# вопросов нет", ": copy в worktree"); so is one followed by a count on a line
# that already speaks Russian (", run 41 passed"), unlike "Run 3 times".
# Only what DIRECTLY follows: a masked `make` is blank, and "run `make` чтобы"
# must not read as "run чтобы" (independent re-review, 2026-10-28).
_RUSSIAN_NEXT = re.compile(r"[ \t]?[а-яё]", re.IGNORECASE)
_COUNT_NEXT = re.compile(r"[ \t]?\d")
_CYRILLIC = re.compile(r"[а-яё]", re.IGNORECASE)
_NEWLINE = re.compile(r"\n")
# A whitespace-free span (`owner/repo`, `claude/branch-name`, `docs/x.md`) names
# a thing; it is handed over only by its own clause, not by a verb or "user"
# in the sentence before (measured 2026-09-30 and 2026-10-28).
_CLAUSE_BREAK = re.compile(r"[.!?;\n]")


@functools.cache  # one message per hook run, split once for all its words
def _break_positions(masked: str, rx: re.Pattern) -> tuple[int, ...]:
    return tuple(m.start() for m in rx.finditer(masked))


# Searched once per message: a "$"-anchored search per word rescans its whole
# clause, 21 s on one 96k clause of "the run" (measured 2026-10-28).
@functools.cache
def _addressed_ends(masked: str) -> frozenset[int]:
    return frozenset(m.end() for m in _EN_ADDRESSED.finditer(masked))


def _clause_head(masked: str, rx: re.Pattern, start: int) -> int:
    breaks = _break_positions(masked, rx)
    before = bisect.bisect_left(breaks, start)
    return breaks[before - 1] + 1 if before else 0


def _any_between(positions: tuple[int, ...], low: int, high: int) -> bool:
    at = bisect.bisect_left(positions, low)
    return at < len(positions) and positions[at] < high


def _in_imperative_slot(masked: str, start: int, end: int) -> bool:
    if _RUSSIAN_NEXT.match(masked, end):
        return False
    if _COUNT_NEXT.match(masked, end) and _any_between(
        _break_positions(masked, _CYRILLIC), _clause_head(masked, _NEWLINE, start), start
    ):
        return False
    head = _clause_head(masked, _SLOT_BREAK, start)
    return bool(_EN_CLAUSE_LEAD.fullmatch(masked, head, start)) or start in _addressed_ends(
        masked
    )


# One pass per message: a clause window searched per span made 2500 spans in
# one clause take 19.5 s (fresh review, 2026-10-28).
@functools.cache
def _counting_verbs(masked: str) -> tuple[int, ...]:
    return tuple(
        verb.start() for verb in _INSTRUCTION_VERB.finditer(masked)
        if _directive_counts(masked, verb)
    )


@functools.cache
def _second_person_spans(masked: str) -> tuple[tuple[int, ...], tuple[int, ...]]:
    found = list(_SECOND_PERSON.finditer(masked))
    return tuple(m.start() for m in found), tuple(m.end() for m in found)


@functools.cache
def _first_person_starts(message: str) -> tuple[int, ...]:
    return tuple(m.start() for m in _FIRST_PERSON.finditer(message))


def _clause_assigns(masked: str, start: int, end: int) -> bool:
    """A whitespace-free span's own clause names its addressee or a counting verb."""
    left, right = _clause_bounds(masked, start, end)
    starts, ends = _second_person_spans(masked)
    if bisect.bisect_right(ends, right) > bisect.bisect_left(starts, left):
        return True
    verbs = _counting_verbs(masked)
    return _any_between(verbs, left, start) or _any_between(verbs, end, right)


def _directive_counts(masked: str, verb: re.Match) -> bool:
    return bool(_RUSSIAN_DIRECTIVE.search(verb.group(0))) or _in_imperative_slot(
        masked, verb.start(), verb.end()
    )


def _clause_bounds(masked: str, start: int, end: int) -> tuple[int, int]:
    breaks = _break_positions(masked, _CLAUSE_BREAK)
    after = bisect.bisect_left(breaks, end)
    return _clause_head(masked, _CLAUSE_BREAK, start), (
        breaks[after] if after < len(breaks) else len(masked)
    )


def load_user_task_guard():
    """Load the canonical action/question classifier instead of cloning it here."""
    path = Path(__file__).with_name("user-task-completion-guard.py")
    spec = importlib.util.spec_from_file_location("stop_phrase_user_task_guard", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load user-task-completion-guard.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def has_measured_disclosure_boundary(context: str) -> bool:
    """True only for an observed public/external boundary, not a hypothetical one."""
    return bool(
        _DISCLOSURE_BOUNDARY.search(context)
        and _BOUNDARY_OBJECT.search(context)
        and _MEASURED_EVIDENCE.search(context)
    )


def get_final_assistant_message(transcript_path: str | None) -> str:
    """Read the transcript file and return the last assistant message text.

    The exact transcript location and format is not documented for Stop hooks
    at the time of writing. This function tries the Claude-Code-typical layout
    and falls back gracefully - if it can't find the transcript, return empty
    string (no false positives).
    """
    if not transcript_path:
        return ""
    p = Path(transcript_path)
    if not p.exists():
        return ""
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    # Transcript is JSONL, iterate from end to find the last assistant entry
    last_content = ""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        inner = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        role = obj.get("role") or inner.get("role")
        if role != "assistant":
            continue
        content = obj.get("content") or inner.get("content")
        if isinstance(content, str):
            last_content = content
        elif isinstance(content, list):
            # Anthropic message format: list of blocks with type/text
            parts = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(block.get("text", ""))
            last_content = "\n".join(parts)
        if last_content:
            break
    return last_content


def final_assistant_message(event: dict, transcript_path: str | None) -> str:
    """Prefer the documented Stop payload; retain transcript compatibility fallback."""
    payload = event.get("last_assistant_message")
    if isinstance(payload, str) and payload.strip():
        return payload
    return get_final_assistant_message(transcript_path)


def _harness_row(obj: dict) -> bool:
    """True for a role=user row that the transcript itself marks as not typed.

    Hook feedback, skill bodies, delivery notices and compaction summaries carry
    isMeta / isCompactSummary; task notifications and peer messages carry their
    own origin.kind. A Stop that took one as the active request could never find
    its evidence-bound work order: measured 2026-09-25, of 2797 such rows in
    sessions with a ledger only three delivery notices were ever recorded, and
    the ledger's envelope now excludes those too.
    """
    origin = obj.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    return bool(obj.get("isMeta") or obj.get("isCompactSummary")) or kind not in (None, "", "human")


def get_user_messages(transcript_path: str | None) -> list[str]:
    """Return all user text newest-first for intent routing across data continuations."""
    if not transcript_path:
        return []
    path = Path(transcript_path)
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    messages: list[str] = []
    for line in reversed(lines):
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        inner = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        role = obj.get("role") or inner.get("role")
        if role != "user" or _harness_row(obj):
            continue
        content = obj.get("content") or inner.get("content")
        if isinstance(content, str):
            text = content.strip()
        elif isinstance(content, list):
            text = "\n".join(
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ).strip()
        else:
            text = ""
        if text:
            messages.append(text)
    return messages


def resolve_user_intent(user_messages: list[str], classifier) -> tuple[str, str]:
    """Find the newest intent-bearing prompt, skipping intervening data and chatter.

    A harness envelope is skipped before it is classified: it reads as a request
    ("Stop hook feedback: ... execute every ... step"), but no work order can
    carry its text. Measured 2026-09-25 in session 339952f5: the guard took its
    own feedback as the request and blocked four Stops over a task that was
    correctly BLOCKED_EXTERNAL on the owner's deletion approval.
    """
    for prompt in user_messages:
        # The ledger records the typed text after host-prepended context; binding
        # compares prompts exactly, so both sides strip the same context.
        prompt = classifier.strip_host_context(prompt)
        if not prompt or classifier.MACHINE_PROMPT_ENVELOPE.match(prompt):
            continue
        if _EXPLICIT_TUTORIAL_REQUEST.search(prompt):
            return "tutorial", prompt
        _, actionable = classifier.classify_prompt(prompt)
        if actionable:
            return "action", prompt
    return "none", ""


def has_evidence_bound_external_task(event: dict, prompt: str, classifier) -> bool:
    """Accept an external handoff only for the exact validated durable work order."""
    root = classifier.repo_root(Path.cwd())
    if root is None:
        return False
    session = classifier.session_id(event)
    for request in classifier.task_requests(root, session):
        if request.get("prompt") != prompt:
            continue
        outcome, _ = classifier.assess_task(root, request)
        return outcome == "BLOCKED_EXTERNAL"
    return False


# Verbs that actually hand a command over. A command SHAPE on its own does not:
# "the repo has `smudge --skip` set" names a setting, "run `foo --bar`" assigns
# work. Measured 2026-09-20: without this, a report that quotes any flag was
# indistinguishable from an instruction, and the guard fired on its own author's
# technical writing -- which is how a guard teaches people to phrase around it
# instead of to finish the work.
# Russian verbs keep every assigning form (imperative, infinitive, "ты ...шь",
# "давайте ...м", imperfective "запускай") and drop only the past tense:
# "запустили"/"выполнила" report finished work, not an assignment.
# A verb hyphen-joined to a word ("pre-install", "set-up") is a compound, not
# a verb: the same _VERB_START/_VERB_END joins as in _USER_WORK_DIRECTIVE.
_INSTRUCTION_VERB = re.compile(
    r"(?i)" + _VERB_START +
    r"(?:run|execute|invoke|launch|paste|enter|type|copy|set|export|"
    r"install|open|visit|click|sign in|log in|login|"
    r"запусти(?:те|ть|шь|м|мте)?|запускай(?:те)?|"
    r"выполни(?:те|ть|шь|м|мте)?|выполняй(?:те)?|"
    r"установи(?:те|ть|шь|м|мте)?|устанавливай(?:те)?|"
    r"сделай(?:те)?|вставь(?:те)?|"
    r"введи(?:те)?|открой(?:те)?|"
    r"пропиши(?:те)?|"
    r"скопируй(?:те)?|набери(?:те)?|"
    r"зайди(?:те)?|войди(?:те)?)" + _VERB_END
)
# A fence only where it opens a line: a ``` mentioned in prose must not pair
# with the real fence and blank the sentence between them.
_FENCED_CODE = re.compile(r"(?m)^[ \t]*```[^\n]*\n[\s\S]*?^[ \t]*```")
# Only whitespace-free spans: a span with spaces may be a mis-paired backtick
# (PowerShell escape, stray quote) swallowing real prose, or a whole command
# whose own verb still signals the hand-off.
_INLINE_NAME = re.compile(r"`[^`\s]+`")
# Linear split (a slash-anchored pattern rescans a long run from every start);
# brackets end a token so "[Откройте](https://...)" keeps its link text.
_TOKEN = re.compile(r"[^\s`\[\]()<>]+")
# "запусти/перезапусти" or "вы/ты" carry a slash but are prose, not a path.
_PATH_SHAPE = re.compile(
    r"^(?:[a-z]:[/\\]|[/~.]|[^/\\]*://)|[/\\].*[/\\]|[/\\][^/\\]*\.\w+$",
    re.IGNORECASE,
)
# A deletion proposal is a plain fence of absolute paths, one per line (rule
# deletion-confirm-and-verify, «Единый формат предложения удаления»): "launch" in
# "….launch.txt" and "user" in "…\user-tasks\…" are words of a path, not a verb or
# an addressee (measured 2026-11-19). A shell-labelled fence, a path with an
# argument, a URL, a chain or any other line keeps the block's own words.
_PLAIN_FENCE_INFO = re.compile(r"(?i)(?:te?xt|plaintext)?")
_ABSOLUTE_PATH = re.compile(
    r"(?i)(?:(?:[\w.-]+@)?(?!(?:https?|s?ftp|file|wss?):)[\w.-]+:/(?!/)|[a-z]:\\|/)[^\s`;&|<>]*"
)


def _lists_paths_only(block: str) -> bool:
    """True for a fenced block whose every non-empty line is one absolute path.

    The shape scan may close a fence at a mid-line ``` ("/opt/x```") while
    Markdown closes it at a later line-start fence, so such a block keeps its words.
    """
    head, _, body = block.partition("\n")
    inner = body.rpartition("```")[0]
    paths = [line.strip() for line in inner.splitlines() if line.strip()]
    return (
        bool(paths)
        and inner.rstrip(" \t").endswith("\n")
        and bool(_PLAIN_FENCE_INFO.fullmatch(head[3:].strip()))
        and all(_ABSOLUTE_PATH.fullmatch(line) for line in paths)
    )

# Measured 2026-09-24: requiring a listed verb or addressee (9c6e170) let an
# instruction through whenever its verb was unlisted ("Feed curl -X POST ...")
# or its addressee was a third party ("ask the release engineer to feed ..."),
# and a `$env:` block after a neutral lead-in ("Команда для входа:") had
# neither. Each is now recognised by grammar, not by growing the verb list,
# and each yields to report grammar around the command: a fresh-context
# review (2026-09-25) found the first cut firing on "Probe `curl ...`
# returned 200", "Clients ask the registry to resolve ...", "Выполнено:" over
# a `$env:` block.

# Setting shell state has no use but to be run next -- unless the lead-in
# reports it, the block is a PS> transcript, or, outside a fence, no command
# follows the assignment: a lone `export KEY=value` names a format.
_ENV_ASSIGNMENT = re.compile(
    r"(?im)\$env:[a-z_]\w*\s*=(?!=)|(?:^|[`;&|]\s*)(?:export|set)[ \t]+[a-z_]\w*="
)
# A further assignment is not a command: `$env:A = 1; $env:B = 2` sets state only.
_CHAINED_COMMAND = re.compile(r"(?i)(?:;|&&|\|\|)\s*(?!\$|(?:export|set)\s)[\w.\\/&'\"]")
_PROMPT_TRANSCRIPT = re.compile(r"(?im)^[ \t]*PS(?: [a-z]:\\[^>\n]*)?>")
_BARE_COMMAND_END = re.compile(r"[.!?](?=\s)|\n")
# Request verb + recipient right before the command, said by the speaker
# (modal, "please", "you") or opening its clause: "Clients ask the registry
# to resolve ..." and "Managed to get Docker to mount ..." describe. Russian
# forms are imperative or infinitive by themselves; "попросили" reports.
_DELEGATION_LEAD = re.compile(
    r"(?i)(?:(?:(?:[.!?:;]\s+|\n[ \t]*(?:[-*>]\s+|\d+[.)]\s+)?)(?:\*\*)?|"
    r"(?:\b(?:please|should|must|could|can|will|would|shall|need to|needs to|have to|"
    r"has to|going to|ought to|let's|you)|'ll)\s+)"
    r"(?:ask|tell|remind|instruct|get|request)(?:\s+[\w@-]+){1,4}?\s+to"
    r"(?:\s+[a-z][\w-]*){0,2}|"
    r"(?<![\w-])(?:попроси(?:те|ть|м|мте)?|поручи(?:те|ть|м|мте)?)(?:\s+[\w-]+){1,4}"
    r")(?P<gap>\s*)$"
)
_REQUEST_STEMS = ("ask", "tell", "remind", "instruct", "get", "request", "попроси", "поручи")
# An imperative opens its clause with a bare verb and no subject. Diary-style
# reports drop the subject too, but in the past tense ("Ran curl ...").
_IMPERATIVE_LEAD = re.compile(
    r"(?i)(?:[.!?;:]\s+|\n[ \t]*(?:[-*>]\s+|\d+[.)]\s+)?)"
    r"(?:(?:then|next|now|finally|also|just|simply|please|and|"
    r"потом|затем|теперь|сначала|далее|пожалуйста|и)\s+)?"
    r"(?P<word>[^\W\d_]+)(?P<gap>\s+)$"
)
# Russian: only the polite plural is unambiguous by its ending; singular
# "-и/-й/-ь" collides with plural nouns and adjectives ("Флаги", "Последний").
_RU_IMPERATIVE = re.compile(r"(?i)^[а-яё]{3,}(?:ите|йте|ьте)$")
_EN_NOT_IMPERATIVE_FORM = re.compile(r"(?i)(?:(?<!e)ed|ing|ly|(?<!s)s)$")
# simplification: irregular pasts cover the report verbs seen in practice,
# not all ~200 of English; a missing one reads a subject-drop report
# ("Wove ...") as an imperative unless a predicate follows the command.
_EN_IRREGULAR_PAST = frozenset("""
    ran sent built wrote got made took gave kept left found brought bought
    caught taught thought went came saw said told held fed led met paid lost
    won spent stood began broke chose drove fell felt flew forgot grew hid knew
    meant rode rose sat slept spoke stole struck threw woke wore done gone seen
    shown known taken given written driven broken chosen forgotten gotten
    hidden spoken thrown dealt drew fought hung shot spun stuck swept bent
    bound fled heard lent lit slid sold sought rebuilt rewrote reran reread hit
""".split())
_EN_NOT_IMPERATIVE = _EN_IRREGULAR_PAST | frozenset("""
    a an the this that these those each every either neither both all any some
    no another other such what which whose my our your his her its their
    i we you he she it they me us them one
    with without via from to for in on at by of after before under over per
    through into onto upon about against between during since until within
    across behind despite except like near off out past than toward towards
    inside outside around along among amid below above beside besides beneath
    throughout underneath unlike versus
    and or but nor so yet if when whenever while because although though
    unless once twice whereas whether where as how why who whom
    also then now here there next still only just even again already not never
    always often too very thus hence instead otherwise meanwhile today
    yesterday tomorrow later earlier first second third finally lastly plus
    however therefore overall moreover furthermore additionally consequently
    indeed nevertheless nonetheless accordingly afterwards anyway likewise
    similarly
    is are was were be been am do does did has have had can could will would
    shall should may might must
    yes ok okay note command output result status error warning example usage
    evidence proof claim scope cause reason source default flag option value
""".split())
# What follows the command in its clause. A report puts its predicate there
# ("Probe `curl ...` returned 200", "Datadir `du -sh` = 135 G", "— ok"); an
# imperative puts a target ("into the deployment page"). The clause is cut at
# a subordinate conjunction, whose verb is not the command's ("Kick `curl`
# once the page is up").
_TAIL_CUT = re.compile(
    r"(?i)[.!?](?=\s|$)|[;\n]|\b(?:and|or|but|once|when|whenever|after|before|until|"
    r"till|if|unless|because|since|while|where|which|that|so)\b"
)
_REPORT_PREDICATE = re.compile(
    r"(?i):(?!\d)|(?<=\s)=|=(?=\s)|[→—–]|->|\s-\s|\b(?:is|are|was|were|be|been|has|"
    r"have|had|does|did|will|would|can|could|should|must|may|might|shall|isn't|"
    r"wasn't|won't|can't|ok|okay|clean|green|red|alive|active|fine|sane)\b|"
    r"\b[a-z]{2,}ed\b|\b(?!если\b)[а-яё]{2,}(?:л|ла|ло|ли)\b|"
    r"\b[а-яё]{3,}(?:ает|яет|ует|еет|ают|яют|уют)\b"
)
_TAIL_WORD = re.compile(r"(?<![\w-])[A-Za-z][a-z]+\b")
# What stands before the command in its clause. A report names what the
# block is ("Content of start.ps1:", "Лог сессии:", "e.g."), or says it in
# the past or passive ("Выполнено:", "прописано", "action is") or the third
# person ("Задача выполняет", "the scheduler runs `...`").
_LEAD_CUT = re.compile(r"(?<!e\.g)(?<!i\.e)[.!?](?=\s)|\n")
_REPORT_LEAD = re.compile(
    r"(?i)\b(?:is|are|was|were|been|has|had|content|contents|log|logs|output|"
    r"transcript|example|format|e\.g)\b|\b(?!(?:need|requir)ed\b)[a-z]{2,}ed\b|"
    r"\b[а-яё]{3,}(?:ено|ано|ято|ыто)\b|\b(?!если\b)[а-яё]{2,}(?:л|ла|ло|ли)\b|"
    r"\b[а-яё]{3,}(?:ает|яет|ует|еет|ают|яют|уют)\b|"
    r"\b(?:содержимое|лог|логи|вывод|пример|например|формат|результат)\b"
)


def _is_bare_imperative(word: str, before_bare_command: bool) -> bool:
    if _RU_IMPERATIVE.match(word):
        return True
    # Before an unquoted command a lowercase word may be the program itself:
    # in "Evidence: git rev-list --left-right" the shape starts at "rev-list".
    # An all-capital word is a label ("TXT `...`"), not a verb.
    if (before_bare_command and not word[0].isupper()) or (len(word) > 1 and word.isupper()):
        return False
    word = word.lower()
    return (
        word.isascii()
        and word not in _EN_NOT_IMPERATIVE
        and not _EN_NOT_IMPERATIVE_FORM.search(word)
    )


def _reports_after(masked: str, end: int) -> bool:
    tail = masked[end:end + 200]
    cut = _TAIL_CUT.search(tail)
    tail = tail[:cut.start()] if cut else tail
    if _REPORT_PREDICATE.search(tail):
        return True
    words = _TAIL_WORD.findall(tail)
    if any(w.lower() in _EN_IRREGULAR_PAST for w in words):
        return True
    # Only the word right after the command can be its verb in "-s":
    # "mirrors the tree", but "into the deployment pages" is a target.
    first = words[0].lower() if words else ""
    return first not in _EN_NOT_IMPERATIVE and bool(re.search(r"[^s]s$", first))


def _reports_before(masked: str, start: int) -> bool:
    text = masked[max(0, start - 200):start].rstrip()
    lead = text[max((m.end() for m in _LEAD_CUT.finditer(text)), default=0):]
    if _REPORT_LEAD.search(lead):
        return True
    words = re.findall(r"[a-z]+", lead.lower())
    if any(w in _EN_IRREGULAR_PAST for w in words):
        return True
    # A verb in "-s" right before the command takes it as its object:
    # "the scheduler runs `...`", unlike "Remaining steps: `...`".
    last = re.search(r"\b([a-z]{3,})$", lead.lower())
    return bool(last) and last.group(1) not in _EN_NOT_IMPERATIVE and bool(
        re.search(r"[^s]s$", last.group(1))
    )


def _sets_shell_state(message: str, masked: str, start: int, end: int, fenced: bool) -> bool:
    if fenced:
        block = message[start:end]
        if not _ENV_ASSIGNMENT.search(block) or _PROMPT_TRANSCRIPT.search(block):
            return False
    else:
        if message.startswith("`", start):
            span = message[start:end]
        elif message[start:start + 5].lower() == "$env:":
            stop = _BARE_COMMAND_END.search(message, start, start + 400)
            span = message[start:stop.start() if stop else start + 400]
        else:
            return False
        if not (_ENV_ASSIGNMENT.search(span) and _CHAINED_COMMAND.search(span)):
            return False
    return not _reports_before(masked, start)
# A question hands a command over only when it asks the reader to act. Measured
# 2026-09-25: "**Остановить тестовую базу `ops-test-pg-claude` на рабочей VM?**",
# a request for the owner's "да" before a deletion, was blocked as homework
# because the window reached "до вас" in the previous list item.
_SENTENCE_BREAK = re.compile(r"[.!?\n]")
_ASKS_READER_TO_ACT = re.compile(
    r"(?i)\b(?:(?:can|could|would|will)\s+you|please|можете|можешь|сможете|сможешь|"
    r"могли\s+бы|мог\s+бы|могла\s+бы|пожалуйста)\b"
)
# "запустить?"/"запустим?" leave the act with the agent; "запустите?"/"запустишь?" do not.
_AGENT_ACTS_FORM = re.compile(r"(?i)(?:ть|ти|м)$")
# A question that opens with a polite imperative or a delegation still asks the
# reader to act, whatever the verb: "Перезапустите `x`?", "Попросите инженера
# скормить `x`?". Audit 2026-09-25: without this the question check cleared
# hand-offs that the unlisted-verb grammar flags.
_FIRST_WORD = re.compile(r"[\s*>\d.)\-«\"'„“]*([^\W\d_]+)")
_RU_DELEGATING = re.compile(r"(?i)^(?:попроси|поручи)(?:те)?$")


def _blank(match: re.Match) -> str:
    return " " * len(match.group(0))


def _blank_path(match: re.Match) -> str:
    token = match.group(0)
    if "/" not in token and "\\" not in token:
        return token
    return _blank(match) if _PATH_SHAPE.search(token.rstrip(".,;:!?'\"")) else token


@functools.lru_cache(maxsize=4)  # one message, judged once per command shape
def _mask_code(message: str) -> str:
    """Blank fenced blocks, quoted names and paths, keeping offsets.

    `data\\export\\x.jsonl` or docs/REVIEW-AND-BOARDS-RUN.md name a thing; the
    words inside them are not the sentence's verb or addressee.
    """
    message = _FENCED_CODE.sub(_blank, message)
    message = _INLINE_NAME.sub(_blank, message)
    return _TOKEN.sub(_blank_path, message)


def asks_for_decision(masked: str, start: int, end: int) -> bool:
    """True when the span's own sentence is a question that leaves the act to the agent.

    Asking the owner "Остановить `x`?" is how a deletion gets its explicit
    approval; "Можете запустить `x --y`?" or "Запустите `x --y`?" still hands
    the command over. English permission questions name their subject ("Should
    I run ...") and are cleared by agent_owns_phrase; a bare English verb in a
    question does not tell who acts, so it does not count here.

    Sentence bounds are found once per message and the verdict once per
    sentence: scanning the whole sentence for every command in it made one long
    question with 2000 commands take 13 s (audit 2026-09-25).
    """
    breaks = _sentence_breaks(masked)
    after = bisect.bisect_left(breaks, end)
    if after == len(breaks) or masked[breaks[after]] != "?":
        return False
    before = bisect.bisect_left(breaks, start) - 1
    head = breaks[before] + 1 if before >= 0 else 0
    return _question_leaves_act_to_agent(masked, head, breaks[after] + 1)


@functools.lru_cache(maxsize=4)  # one message, split once for all its commands
def _sentence_breaks(masked: str) -> tuple[int, ...]:
    return tuple(m.start() for m in _SENTENCE_BREAK.finditer(masked))


@functools.lru_cache(maxsize=256)  # one verdict per question sentence
def _question_leaves_act_to_agent(masked: str, head: int, tail: int) -> bool:
    sentence = masked[head:tail]
    if _ASKS_READER_TO_ACT.search(sentence):
        return False
    first = _FIRST_WORD.match(sentence)
    if first and (_RU_IMPERATIVE.match(first.group(1)) or _RU_DELEGATING.match(first.group(1))):
        return False
    return not any(
        _RUSSIAN_DIRECTIVE.search(verb.group(0))
        and not _AGENT_ACTS_FORM.search(verb.group(0))
        for verb in _INSTRUCTION_VERB.finditer(sentence)
    )


def shape_is_instruction(message: str, start: int, end: int) -> bool:
    """True when a command-shaped span is actually being assigned to someone.

    The window is the surrounding sentence, where an instruction puts its
    addressee ("you", "вам"), a listed imperative ("run", "запусти"), a
    request to a third party ("ask the engineer to"), or opens with a bare
    verb ("Feed curl ..."). A span with none of these is being described,
    not handed over; so is one whose clause reports it, and one inside a
    question that asks for a decision. Shell state being set is handed over
    unless its lead-in reports it.
    """
    shape = message[start:end]
    fenced = message.startswith("```", start)
    base = _mask_code(message)
    # A fence introduced by a question is left to the window: "Не работает?"
    # above a command block hands that command over. The question comes before
    # shell state: "Выполнить `$env:X = 1; psql ...`?" asks the owner to decide.
    if not fenced and asks_for_decision(base, start, end):
        return False
    if _sets_shell_state(message, base, start, end, fenced):
        return True
    # Grammar alone speaks only for a command; a whitespace-free span such as
    # `docs/x.md` or `--verbose` after "File"/"Flag" names a thing.
    if not fenced and not re.search(r"\S\s+\S", shape.strip("`")):
        return _clause_assigns(base, start, end)
    left, right = max(0, start - 180), min(len(message), end + 80)
    masked = base
    if fenced and not _lists_paths_only(shape):
        # A fenced block judged as the shape keeps its own words; a block the
        # agent ran and shows as evidence is cleared by agent_owns_phrase. A
        # list of paths stays blank: only the prose around it can hand it over.
        masked = masked[:start] + shape + masked[end:]
    window = masked[left:right]
    verbs = list(_INSTRUCTION_VERB.finditer(masked, left, right))
    if _SECOND_PERSON.search(window) or any(
        not start <= verb.start() < end and _directive_counts(masked, verb) for verb in verbs
    ):
        return True
    # A verb inside the command is its own word ("claude auth login --x"), unless
    # its clause reports the span as a quoted value ("`Open https://…` returns").
    if any(start <= verb.start() < end for verb in verbs) and (
        fenced or not (_reports_after(base, end) or _reports_before(base, start))
    ):
        return True
    lead =("\n" if left == 0 else "") + masked[left:start]

    def touches(grammar: re.Match | None, searched: str) -> bool:
        # The grammar must touch the command in the raw text: masking blanks a
        # path or a mis-paired backtick span, which must not bring a far word near.
        gap = start - (len(searched) - grammar.start("gap")) if grammar else start
        return bool(grammar) and not message[gap:start].strip()

    # The $-anchored grammar is tried from every position of what it searches,
    # so each is searched only where it can match: a request needs its verb,
    # and an opener, an adverb and one word fit in the last 80 characters.
    # Measured 2026-09-25 by a parallel session: ~50 us per command without
    # this, a second on 16k commands, under a Stop hook with no timeout.
    lower = lead.lower()
    if any(stem in lower for stem in _REQUEST_STEMS) and touches(
        _DELEGATION_LEAD.search(lead), lead
    ):
        return True
    near = lead[-80:]
    if not any(mark in near for mark in ".!?;:\n"):
        return False
    opener = _IMPERATIVE_LEAD.search(near)
    return (
        touches(opener, near)
        and _is_bare_imperative(opener.group("word"), not message.startswith("`", start))
        and not _reports_after(base, end)
    )


def agent_owns_phrase(message: str, start: int) -> bool:
    """True when the nearest explicit subject in this sentence is the agent."""
    stop = start
    if message.startswith("```", start):
        # A completed command is commonly shown on the next line as evidence.
        # Bind the whole fenced block to the immediately preceding ownership claim.
        stop = len(message[:start].rstrip())
    head = _clause_head(message, _CLAUSE_BREAK, stop)
    # Without an I/we in the sentence nothing else matters. Copying the prefix
    # per word first made 12k "please run" in one sentence take 32 s (2026-10-28).
    if not _any_between(_first_person_starts(message), head, stop):
        return False
    context = message[head:stop]
    first = list(_FIRST_PERSON.finditer(context))
    if not first:
        return False
    delegated = _DELEGATED_TO_CONTEXT.search(context)
    if delegated and delegated.group("actor").lower() not in _AGENT_TO_CONTROLS:
        return False
    second = list(_SECOND_PERSON.finditer(context))
    return not second or first[-1].start() > second[-1].start()


def _same_command(text: str) -> str:
    """One spelling of a command: outer space dropped, double quotes read as single.

    A command with `$`, a backtick or a backslash keeps its quotes: there the two
    kinds of quotes mean different things.
    """
    text = text.strip()
    return text if re.search(r"[$`\\]", text) else text.replace('"', "'")


def owner_only_commands(transcript_path: str | None) -> frozenset[str]:
    """Commands a guard refused for good (OWNER_ONLY_STEP) since the owner's last message.

    Only the harness writes `permissionDecision` into a row, so a command that
    prints the marker does not count, and neither does a refusal in a subagent.
    """
    from safety_common import OWNER_ONLY_STEP

    calls: dict[str, str] = {}
    refused: set[str] = set()
    try:
        lines = Path(transcript_path or "").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict) or row.get("isSidechain"):
            continue
        message = row.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if message.get("role") == "assistant":
            for block in blocks:
                asked = block.get("input")
                if isinstance(asked, dict) and isinstance(asked.get("command"), str):
                    calls[str(block.get("id"))] = asked["command"]
            continue
        if message.get("role") != "user":
            continue
        typed = isinstance(content, str) or any(b.get("type") == "text" for b in blocks)
        if typed and not _harness_row(row):
            refused.clear()   # a new message from the owner: an older refusal proves nothing now
            continue
        decision = row.get("permissionDecision")
        if not (isinstance(decision, dict) and decision.get("decision") == "reject"
                and decision.get("source") == "hook"):
            continue
        for block in blocks:
            said = block.get("content")
            if isinstance(said, list):
                said = "".join(str(b.get("text", "")) for b in said if isinstance(b, dict))
            reason = re.sub(r"^PreToolUse:\w+ hook error:\s*", "", str(said or ""))
            command = calls.get(str(block.get("tool_use_id")))
            if command and reason.startswith(OWNER_ONLY_STEP):
                refused.add(_same_command(command))
    return frozenset(refused)


# The end of a message that hands one command over: a sentence of its own that holds only the
# verb, then the command, then nothing.
_LAST_HANDOVER = re.compile(
    r"(?:\A|(?<=[.!?\n]))[ \t]*(?i:нажми(?:те)?\s+run|запусти(?:те)?|выполни(?:те)?|run|execute)(?:\s*:)?\s*"
    r"(?:```[^\n`]*\n(?P<fence>[^`]+)```|`(?P<span>[^`\n]+)`\.?)\s*\Z"
)


# Orders _USER_WORK_DIRECTIVE does not know. Alone they pass there; beside a closing hand-over they
# used to be blocked by its verb, so with one of them in the text the hand-over is not exempt.
_OTHER_ORDER = re.compile(
    r"(?i)" + _VERB_START + r"(?:(?:удали|сотри|останови|перезапусти|перезагрузи|отключи|выключи|включи|"
    r"сделай|поставь|перенеси|замени|поменяй|исправь|обнови|добавь|убери|проверь|зайди|войди|смени)(?:те)?|"
    r"(?:delete|remove|stop|restart|reboot|disable|enable|install|update|change|fix|add|check))" + _VERB_END
)


def without_owner_only_steps(message: str, refused: frozenset[str]) -> str:
    """The message minus its closing hand-over of a refused command.

    Only the last sentence qualifies, with nothing beside the verb and the command, and only
    when the text before it gives no other order. That text is read as written, code and paths
    included: a masked path once hid the verb glued to it. Work written next to the command once passed
    on the verb removed with it (review 2026-12-28: "Запусти `CMD` и потом удали ...").
    """
    last = _LAST_HANDOVER.search(message) if refused else None
    if (last and _same_command(last.group("fence") or last.group("span")) in refused
            and not _OTHER_ORDER.search(message, 0, last.start())):
        return message[:last.start()]
    return message


def agent_capable_user_homework(
    message: str,
    user_messages: list[str],
    event: dict,
    refused: frozenset[str] = frozenset(),
) -> str | None:
    """Detect an executable machine step handed back during an action request."""
    message = without_owner_only_steps(message, refused)
    try:
        classifier = load_user_task_guard()
    except Exception as exc:  # keep an advisory detector from breaking every Stop
        print(f"[stop-phrase-guard] action classifier unavailable: {exc}", file=sys.stderr)
        return None
    intent, prompt = resolve_user_intent(user_messages, classifier)
    if intent != "action":
        return None
    masked = _mask_code(message)
    shapes = find_command_shapes(message)
    # A directive word inside a quoted command is that command's word; the
    # shape check below judges the span ("`Запусти https://…` возвращал …").
    inline = [s.span() for s in shapes if message.startswith("`", s.start())]
    inline_starts = [span[0] for span in inline]

    def quoted(pos: int) -> bool:
        at = bisect.bisect_right(inline_starts, pos) - 1
        return at >= 0 and pos < inline[at][1]

    directives = [
        match
        for match in _USER_WORK_DIRECTIVE.finditer(masked)
        if not quoted(match.start())
        and (_RUSSIAN_DIRECTIVE.search(match.group(0))
             or (_in_imperative_slot(masked, match.start(), match.end())
                 and not agent_owns_phrase(message, match.start())))
    ]
    command_shapes = [
        match
        for match in shapes
        # agent_owns_phrase rescans the text before each span: asked only of
        # instructions, 5000 spans in one clause take 0.2 s instead of 4.5 s.
        if shape_is_instruction(message, match.start(), match.end())
        and not agent_owns_phrase(message, match.start())
    ]
    if not directives and not command_shapes:
        return None
    # A genuine human-only boundary is valid only after the agent has executed
    # the machine-owned prefix and is asking for the irreducibly human input.
    human_boundary = bool(
        _HUMAN_ONLY_INPUT.search(message) or _PHYSICAL_HUMAN_BOUNDARY.search(message)
    )
    if _COMPLETED_MACHINE_PREFIX.search(message) and human_boundary:
        allowed = _HUMAN_ONLY_DIRECTIVE
        physical = bool(_PHYSICAL_HUMAN_BOUNDARY.search(message))
        machine_directives = []
        for directive in directives:
            value = directive.group(0)
            if allowed.fullmatch(value):
                continue
            if physical and _PHYSICAL_ONLY_DIRECTIVE.fullmatch(value):
                continue
            machine_directives.append(directive)
        if not machine_directives and not command_shapes:
            return None
    if has_evidence_bound_external_task(event, prompt, classifier):
        return None
    trigger = directives[0] if directives else command_shapes[0]
    return trigger.group(0)


def scan_phrases(message: str) -> list[tuple[str, str]]:
    """Return list of (category, matched_text) hits in the message."""
    lower = message.lower()
    # Whole-message meta suppression: a message that names the guard/its categories is
    # documenting it, not deferring. (Fixes the guard firing on its own description.)
    if any(sm in lower for sm in STRONG_META_MARKERS):
        return []
    hits: list[tuple[str, str]] = []
    for category, patterns in PHRASE_CATEGORIES:
        for pat in patterns:
            m = re.search(pat, lower, re.IGNORECASE)
            if not m:
                continue
            # Suppress if this looks like meta-discussion
            start = max(0, m.start() - 200)
            end = min(len(lower), m.end() + 200)
            context = lower[start:end]
            if any(marker.lower() in context for marker in META_DISCUSSION_MARKERS):
                continue
            if category == "private_credential_refusal" and has_measured_disclosure_boundary(context):
                continue
            hits.append((category, m.group(0)))
    return hits


# Also the text the harness echoes back as a role=user "Stop hook feedback:" row.
HOMEWORK_REASON = (
    "Agent-owned work was handed back to the user: the active request asks for an "
    "outcome, while the final message tells the user to copy, paste, or run an "
    "available machine operation. Read the supplied message/file/image data and "
    "execute every reversible in-scope machine step yourself. If an OTP, CAPTCHA, "
    "physical confirmation, or other human-only input remains, first run the machine "
    "prefix, report the observed waiting prompt, and request only that minimal input. "
    "A real inaccessible environment must bind the exact work order to an evidence-backed "
    "durable BLOCKED_EXTERNAL state; Blocker/Access inventory/Needed authority/Recheck "
    "labels in prose alone do not count. A command that a guard refused with OWNER-ONLY STEP "
    "after the owner's last message may be handed over: a closing sentence with only the verb "
    "and exactly that command, nothing added and nothing after it."
)


def main() -> int:
    # Read Stop hook input from stdin (JSON with transcript path, session, etc)
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        event = {}

    # Transcript path field varies by Claude Code version; try common names.
    transcript_path = (
        event.get("transcript_path")
        or event.get("transcriptPath")
        or event.get("transcript")
        or os.environ.get("CLAUDE_CODE_TRANSCRIPT_PATH")
    )

    # Counter marker: keep enforcing repeated deferrals (up to MAX_FIRES) instead of
    # giving up after the first block — but cap it so a truly unavoidable phrase can't
    # hard-deadlock the session. (User 2026-06-09: "всегда всё доделываем до конца".)
    MAX_FIRES = 3
    cwd = Path.cwd()
    marker = cwd / ".claude" / ".stop-phrase-guard-fired"
    fires = 0
    if marker.exists():
        try:
            fires = int((marker.read_text(encoding="utf-8").strip() or "0"))
        except (ValueError, OSError):
            fires = 0
    if fires >= MAX_FIRES:
        return 0

    message = final_assistant_message(event, transcript_path)
    if not message:
        return 0  # no transcript, no-op

    hits = scan_phrases(message)
    homework = agent_capable_user_homework(
        message,
        get_user_messages(transcript_path),
        event,
        owner_only_commands(transcript_path),
    )
    if homework:
        hits.append(("agent_capable_user_homework", homework))
    if not hits:
        return 0

    # Group hits by category for readable output
    by_cat: dict[str, list[str]] = {}
    for cat, phrase in hits:
        by_cat.setdefault(cat, []).append(phrase)

    details = "; ".join(
        f"{cat}: '{by_cat[cat][0]}'"
        + (f" (+{len(by_cat[cat]) - 1} more)" if len(by_cat[cat]) > 1 else "")
        for cat in by_cat
    )

    # Increment the fire counter (block now; allow up to MAX_FIRES blocks per session)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(str(fires + 1), encoding="utf-8")

    user_homework = "agent_capable_user_homework" in by_cat
    credential_refusal = "private_credential_refusal" in by_cat
    reason = (
        HOMEWORK_REASON
        if user_homework
        else (
            "Private-context credential refusal: this Claude/Codex working chat is inside "
            "the configured trust boundary. Do not refuse, mask, or replace with a file "
            "pointer when the exact credential is needed to perform or verify the requested "
            "work. Show/use the required value, or name the measured PUBLIC/external boundary "
            "that makes disclosure invalid. Do not dump unrelated credentials."
            if credential_refusal
            else (
                f"Regression phrase guard: the final message contains "
                f"behavioral tells that signal degraded reasoning ({details}). "
                f"Before ending, either (a) actually finish the work, or (b) "
                f"explicitly explain what is blocking and what concrete next "
                f"step is needed. Per rules/finish-the-task.md: do NOT end by asking "
                f"'что дальше?' or offering a menu of options while planned work "
                f"remains — keep doing it in order. A legitimate deferral must be a "
                f"documented canonical status (missing-data, missing-dep, arch-decision, "
                f"scope-explosion, or inaccessible-repo) or real context overflow; it needs "
                f"the required record and evidence. An external blocker is evidence-backed, "
                f"not a label in prose. After a genuine conclusion, you may end."
            )
        )
    )
    response = {
        "decision": "block",
        "reason": reason,
    }
    print(json.dumps(response))
    return 0


# One question listing many commands. Audit 2026-09-25: 2000 of them took 13.4 s
# when every command rescanned its whole sentence.
QUESTION_RUN = 2000
# Measured 2026-09-25 on this machine: 0.08 s warm, 0.42 s cold when linear;
# 18.6 s when quadratic. The limit sits about 6x from each.
QUESTION_RUN_LIMIT = 3.0


def _self_test() -> int:
    """Prove the handoff detector still separates describing from assigning.

    28 of these hand a command over and must stay caught; 31 only name
    one or ask for a decision and must not fire. Without the mandatory-red half,
    loosening the detector would be indistinguishable from breaking it. Every case also
    holds the linear shape scan to the regex it replaces. The last checks
    bound time on long unbroken runs: masking, and the whole hand-off check.
    """
    run_ru = "запусти"
    cases = [
        ("describes a setting",
         "у репозитория "
         "стоит `smudge --skip`", False),
        ("states an outcome",
         "`git push --force-with-lease` теперь "
         "проходит", False),
        ("names a flag in passing",
         "the policy check reads `--pull never` from the env", False),
        # Measured 2026-09-24: a location report was blocked twice, by the past
        # tense of "запусти" and by "export"/"RUN" read out of quoted paths.
        ("past tense reports finished work",
         f"вчера {run_ru}ли прогон на сервере `build-rev`", False),
        ("verb inside a quoted path",
         "описания лежат в `data\\export\\pin-text.jsonl`", False),
        ("word inside a quoted filename",
         "отчёт лежит в `docs/REVIEW-AND-BOARDS-RUN.md`", False),
        # 2026-09-26: a hyphen inside a word is no longer a flag, so the two
        # cases above have no shape. These keep a real flag or drive path to
        # go on exercising the same grammar.
        ("past tense before a real flag",
         f"вчера {run_ru}ли прогон на сервере `build-rev --once`", False),
        ("verb inside a quoted drive path",
         "описания лежат в `D:\\data\\export\\pin-text.jsonl`", False),
        ("russian imperative", f"{run_ru} `claude auth login --claudeai`", True),
        ("russian plural imperative",
         f"{run_ru}те `claude auth login --claudeai`", True),
        # Independent review 2026-09-24: forms the first cut of this fix lost.
        ("russian future second person",
         f"Потом {run_ru}шь `python -m foo --bar`.", True),
        ("russian imperfective imperative",
         "Запускай `npm run dev --host`", True),
        ("stray backtick must not swallow prose",
         f"Файл `config.json и потом {run_ru}те `python -m foo --bar`.", True),
        ("bare remaining step",
         "Остался один шаг: `claude auth login --claudeai`.", True),
        # Second review pass: masking must not reach prose or the fence itself.
        ("fenced command after a neutral lead-in",
         "Вот команда:\n```powershell\npython -m telegram_live_cli auth --login\n```",
         True),
        ("slash between two verbs is prose",
         f"{run_ru.capitalize()}/пере{run_ru} сервис: `systemctl restart foo --now`.",
         True),
        ("link text is prose, only its target is a path",
         f"[{run_ru.capitalize()}те](https://github.com/o/r/actions/workflows/ci.yml)"
         " workflow `ci --ref main`.", True),
        ("fence named in prose does not pair with the real one",
         f"Блоки оформляются через ```. {run_ru.capitalize()}те:\n```\npython -m foo --bar\n```",
         True),
        ("english imperative", "run `claude auth login --claudeai` to finish", True),
        ("addressed to a person",
         "тебе нужно `claude auth login --claudeai`",
         True),
        # 2026-09-24: an instruction whose verb is unlisted, whose recipient is
        # a third party, or whose only content is shell state. Each was silent
        # since 9c6e170.
        ("unlisted verb opening the sentence",
         "Feed curl -X POST https://example.invalid/hook into the deployment page.", True),
        ("russian polite imperative outside the list",
         "Скормите `curl -X POST https://example.invalid/hook` странице.", True),
        ("delegation to a third party",
         "We should ask the release engineer to feed curl -X POST "
         "https://example.invalid/hook into the deployment page.", True),
        ("russian delegation to a third party",
         "Попросите инженера скормить `curl -X POST https://example.invalid/hook`.", True),
        ("environment block after a neutral lead-in",
         "Команда для входа:\n```\n$env:TG_ID = '1'; python -m tg auth\n```", True),
        # Found by replaying 9580 real final messages: the first cut fired on these.
        ("subject-drop report in the past tense",
         "Ran curl -X POST https://example.invalid/hook: HTTP 200.", False),
        ("program name before its unquoted subcommand",
         "Evidence: git rev-list --left-right --count HEAD...origin/main -> 0 0.", False),
        ("masked path must not bring a far word near",
         "Started: python C:\\x\\delivery.py start --intent-id f98 --title x", False),
        ("mis-paired backticks after a preposition",
         "Inside `store`, two content-addressed stores — `results` ~610 GB.", False),
        ("mis-paired backticks after a noun",
         "Volume `store`, two content-addressed stores — `results` ~610 GB.", False),
        ("mis-paired backticks over a real flag",
         "Inside `store`, two stores kept with --dedupe — `results` ~610 GB.", False),
        ("a noun before a quoted name", "Branch `fix/stop-guard` for the fix.", False),
        ("a lone inline assignment names a setting",
         "`$env:TG_ID = '1'` задан в профиле PowerShell.", False),
        ("a past request reports a delegation already made",
         "I asked the release engineer to feed curl -X POST https://example.invalid/hook.",
         False),
        # Fresh-context review 2026-09-25: the first cut fired on report
        # grammar around a command. The red half guards the fixes' own limits.
        ("a subordinate clause is not the command's predicate",
         "Kick `curl -X POST https://example.invalid/hook` once the page is up.", True),
        ("delegation opening its clause", "Tell ops to feed curl -X POST https://example.invalid/hook.",
         True),
        ("remaining shell state inline",
         "Remaining: `$env:TG_ID = '1'; python -m tg auth` on the deploy box.", True),
        ("a predicate after the command",
         "Probe `curl -sI https://example.invalid/health` returned 200 in 41 ms.", False),
        ("a discourse adverb and a verb in -s",
         "However `git diff a1..b2 -- web/index.html` shows the block was added here.", False),
        ("an equation after the command", "Datadir `du -sh` = 135 G.", False),
        ("an all-capital label", 'TXT `"127.0.0.1 refused, see https://example.invalid/why"`', False),
        ("a predicate later in the clause",
         "Note: bare `cmake -P` without the version line errored.", False),
        ("a checklist result after a dash",
         "- Guard `python hooks/stop-phrase-guard.py --self-test` — ok", False),
        ("a request verb said by its subject",
         "Clients ask the registry to resolve https://example.invalid/v2/ before pulling.", False),
        ("a causative after an infinitive", "Managed to get Docker to mount C:\\data read-only.", False),
        ("a second assignment is not a command",
         "Профиль PowerShell: `$env:PYTHONUTF8 = '1'; $env:PYTHONIOENCODING = 'utf-8'`.", False),
        ("a past lead-in reports a block",
         "Выполнено:\n```powershell\n$env:PYTHONUTF8='1'; python scripts/build.py --release\n```",
         False),
        ("a prompt transcript",
         "Сессия:\n```\nPS> $env:TG_ID = '1'\nPS> python -m tg auth --status\n```", False),
        ("an unquoted command stops at its sentence",
         "Проверено: python -m pytest -q прошёл; окружение `$env:CI = 1`; всё зелёное.", False),
        ("a copula before an inline assignment",
         "Scheduled task action is `$env:PYTHONUTF8=1; python D:\\jobs\\sync.py --once`.", False),
        ("a decision about CI is not a delegation",
         "Решили: пусть CI сам гоняет `pytest -q --maxfail 1` на каждом пуше.", False),
        # 2026-09-25: a yes/no question asks for a decision. The first list item
        # puts "вас" inside the old window of the second, which is what fired.
        ("permission questions before deletions",
         "1. **Удалить `D:\\x\\.git\\index.lock`?** Пока он есть, до вас не доедут звуки.\n"
         "2. **Остановить тестовую базу `ops-test-pg-claude` на рабочей VM?** "
         "Тесты закончены; при остановке контейнер удалится сам.", False),
        ("infinitive question leaves the act to the agent",
         f"{run_ru.capitalize()}ть `npm run build --prod` сейчас?", False),
        ("question asking the reader to act",
         f"Можете {run_ru}ть `claude auth login --claudeai`?", True),
        ("russian imperative inside a question",
         f"{run_ru.capitalize()}те `claude auth login --claudeai`, хорошо?", True),
        ("english request question", "Could you run `claude auth login --claudeai`?", True),
        # Audit 2026-09-25 of the merge with the unlisted-verb grammar.
        ("a permission question that sets shell state",
         "Выполнить `$env:PGPASSWORD = 'x'; psql -h db -c 'DROP DATABASE ops_test'`?", False),
        ("an unlisted polite imperative in a question",
         "Прогоните `pytest -q tests/ --maxfail 1`?", True),
        ("a restart asked of the reader", "Перезапустите `autostart.pyw --restart`?", True),
        ("a delegation asked as a question",
         "Попросите инженера скормить `curl -X POST https://example.invalid/hook`?", True),
        ("a polite imperative question that sets shell state",
         "Выполните `$env:PGPASSWORD = 'x'; psql -h db -c 'SELECT 1'`?", True),
        ("question after the command is not its sentence",
         f"{run_ru.capitalize()}те `claude auth login --claudeai`. Получилось?", True),
    ]
    fails = []
    for label, text, want in cases:
        shapes = find_command_shapes(text)
        reference = [m.span() for m in _COMMAND_HANDOFF_SHAPE.finditer(text)]
        if [s.span() for s in shapes] != reference:
            fails.append(f"{label}: shape scan disagrees with the regex")
        if not shapes:
            # A describing case with no shape is not flagged; a hand-off must have one.
            if want:
                fails.append(f"{label}: no command shape matched at all")
            continue
        got = any(shape_is_instruction(text, s.start(), s.end()) for s in shapes)
        if got != want:
            fails.append(f"{label}: expected flagged={want}, got {got}")
    for label, text in (
        ("quoted filename", "отчёт — `docs/REVIEW-AND-BOARDS-RUN.md`"),
        ("bare path", "Отчёт лежит в docs/REVIEW-AND-BOARDS-RUN.md."),
        ("fenced output", "Я " + run_ru + "ла:\n```\nnpm run test --ci\n```"),
    ):
        if list(_USER_WORK_DIRECTIVE.finditer(_mask_code(text))):
            fails.append(f"directive read out of a {label}")
    owned_fence = "Я " + run_ru + "ла:\n```\nnpm run test --ci\n```"
    if not agent_owns_phrase(owned_fence, owned_fence.index("```")):
        fails.append("agent's own fenced output not bound to its owner")
    long_run = "Хэш: " + "A" * 100_000 + " готово."
    started = time.perf_counter()
    _mask_code(long_run)
    if time.perf_counter() - started > 1.0:  # quadratic scan took ~97 s here
        fails.append("masking a 100k unbroken run is not linear")
    # Through the same call the Stop hook makes; the control proves that call
    # reaches the shape scan rather than returning before it.
    prompt = "Настрой всё и запусти авторизацию."
    control = "Остался один шаг: `claude auth login --claudeai`."
    if agent_capable_user_homework(control, [prompt], {}) != "`claude auth login --claudeai`":
        fails.append("timed path does not reach the command-shape scan")
    path_run = "a/" + "b." * 50_000
    started = time.perf_counter()
    verdict = agent_capable_user_homework(path_run, [prompt], {})
    if time.perf_counter() - started > 1.0:  # the shape regex alone took ~100 s here
        fails.append("the hand-off check on a 100k path-like run is not linear")
    if verdict is not None:
        fails.append(f"a bare path-like run was read as a hand-off: {verdict[:40]!r}")
    many = "Удалить " + ", ".join(f"`rm -f /tmp/x{i}.log`" for i in range(QUESTION_RUN)) + "?"
    started = time.perf_counter()
    verdict = agent_capable_user_homework(many, [prompt], {})
    if time.perf_counter() - started > QUESTION_RUN_LIMIT:
        fails.append(f"one question with {QUESTION_RUN} commands is not judged in linear time")
    if verdict is not None:
        fails.append(f"a long permission question was read as a hand-off: {verdict[:40]!r}")
    # Measured 2026-09-26: a finished report naming a hyphenated repo was
    # blocked because "-code" inside `claude-code-config` read as a flag and a
    # "тебе" nearby read as its addressee. The prompt quotes another agent's
    # hand-off, which makes the request an action. The control keeps a real
    # flag in the same sentence so the case still reaches the shape scan.
    quoted = ("Ответ другого агента:\n```\nrm \"C:/x/.git/index.lock\"\n```\n"
              "это нужно сделать тебе в своём терминале. Разберись.")
    for label, text, want in (
        ("a hyphenated repo name in a report",
         "Правки закоммичены в `claude-code-config` (99dadf9). "
         "Тебе больше ничего делать не нужно.", None),
        ("control: a flag in the same report",
         "Правки закоммичены в `claude-code-config --force` (99dadf9). "
         "Тебе больше ничего делать не нужно.", "`claude-code-config --force`"),
    ):
        shapes = [m.span() for m in find_command_shapes(text)]
        if shapes != [m.span() for m in _COMMAND_HANDOFF_SHAPE.finditer(text)]:
            fails.append(f"{label}: shape scan disagrees with the regex")
        got = agent_capable_user_homework(text, [quoted], {})
        if got != want:
            fails.append(f"{label}: expected {want!r}, got {got!r}")
    # Measured 2026-09-30 (session 12aced49): a finished report was read as a
    # hand-off because "open" in "open-source" matched as an imperative; a
    # hyphen is a word boundary, so every such compound did. One case per side
    # of each regex; the controls keep the same verbs standing alone, or
    # before the particle "-ка", and those must still be caught.
    npm = "`npm ci --ignore-scripts`"
    for label, text, want in (
        ("open-source in a report",
         "Нашла три open-source с живым числом звёзд, сравнение в отчёте.", None),
        ("set-up in a report", "The set-up is finished; the service answers 200.", None),
        ("auto-open in a report", "The auto-open setting stays on.", None),
        ("open-source with a non-breaking hyphen",
         "Нашла три open\u2011source с живым числом звёзд.", None),
        ("a suspended hyphen", "Both open- and closed-source builds pass.", None),
        ("pre-install beside a reported command",
         f"The pre-install hook {npm} returned 0.", None),
        ("install-time beside a reported command",
         f"The install-time hook {npm} returned 0.", None),
        ("control: a bare open with a URL",
         "Open https://example.com/settings and confirm the token.", "Open"),
        ("control: a bare install before a command", f"Install {npm} first.", npm),
        ("control: an imperative with -ка", f"Запусти-ка {npm} у себя.", "Запусти"),
        ("control: -ка on a verb outside the directive list",
         f"Пропиши-ка {npm} в пайплайн.", npm),
    ):
        got = agent_capable_user_homework(text, [prompt], {})
        if got != want:
            fails.append(f"{label}: expected {want!r}, got {got!r}")
    # Measured 2026-09-30 (REQ-1536EA2F40F5) and 2026-10-28: factual reports
    # blocked by a repo or branch name in backticks with "Пользователь"/"open"
    # elsewhere in the sentence, and by English words used as nouns or counts
    # in Russian prose. Each must be silent; the controls keep the same verbs
    # and spans in instruction position and must stay caught.
    push = "git " + "push origin main"
    for label, text, want in (
        ("a repo name with a user nearby",
         "Репозитория `example-org/seamguard` пока нет (404). Пользователь видит ошибку.", None),
        ("branch names in a report",
         "Коммит совпадает с веткой `claude/system-map-reanchor-20260927` и "
         "`codex/release-service-installer-integration-20260930`; open вопросов нет.", None),
        ("english words as counts in russian prose",
         "Сверка: 10 join, 4 set, 58 расхождений; итого 125 set.", None),
        ("paths and a repo in a russian report",
         "Готово. Правка в `hooks/stop-phrase-guard.py`, отчёт в "
         "`.agent/user-tasks/REQ-1536EA2F40F5/state.json`, репозиторий "
         "`AnastasiyaW/codex-claude-code-config`. Пользователь больше ничего не делает.", None),
        ("english words inside russian clauses",
         "Итог: copy в worktree совпадает, run 41 passed.", None),
        ("an english noun mid-sentence",
         "The check takes the working-tree copy and the result is green.", None),
        ("a verb after a negated modal",
         "Agent B of the pre-push scan couldn't run, so the scan stopped.", None),
        ("a quoted english test input",
         "The probe `Open https://example.invalid/x` returns `'Open'` from the old code.", None),
        ("a quoted russian test input",
         f"Тестовый вход `{run_ru.capitalize()} https://example.invalid/x` возвращал ответ.",
         None),
        ("control: a quoted russian command with no report",
         f"Дальше `{run_ru.capitalize()} https://example.invalid/x` у себя.",
         f"`{run_ru.capitalize()} https://example.invalid/x`"),
        ("control: a quoted english command with no report",
         "Next: `Open https://example.invalid/x` in the browser.",
         "`Open https://example.invalid/x`"),
        ("control: run with a command in the terminal",
         "Run `npm test` in your terminal.", "Run"),
        ("control: please copy", "Please copy this into PowerShell.", "copy"),
        ("control: russian imperative before a command",
         f"{run_ru.capitalize()} у себя `python x.py`.", run_ru.capitalize()),
        ("control: run a push", f"Run `{push}`.", "Run"),
        ("control: set an assignment", "Set `FOO=1` and run it.", "Set"),
        ("control: run a path", "Run `scripts/deploy.sh` before the release.", "Run"),
        ("control: a bare span after its verb", "Before the release, run `scripts/deploy.sh`.",
         "run"),
        ("control: a single span with a russian verb in its clause",
         "Файл `docs/report.md` открой и проверь.", "открой"),
        ("control: could you", "Could you run the tests on your machine?", "run"),
        ("control: a lead clause", "To finish, run the installer.", "run"),
        ("control: a bullet", "Осталось:\n- copy the token into the form.", "copy"),
        # Fresh-context review 2026-10-28: hand-offs the first cut of this fix lost.
        ("control: two modals", "You will need to run the installer yourself.", "run"),
        ("control: need you to", "I need you to run the installer.", "run"),
        ("control: don't forget to", "Don't forget to run the installer.", "run"),
        ("control: a count after an english imperative", "Run 3 times to warm the cache.",
         "Run"),
        ("control: after a dash", "Remaining step — run the installer yourself.", "run"),
        ("control: a task box", "- [ ] Run the installer.", "Run"),
        ("control: a russian lead adverb", "Затем run the installer.", "run"),
        ("control: a russian addressee", "Тебе нужно run `npm test`.", "run"),
        # Independent re-review 2026-10-28: a masked one-word command between
        # the verb and Russian text hid the verb.
        ("control: a one-word command before russian",
         "Затем run `make` чтобы собрать релиз.", "run"),
        ("control: the same after a report",
         "Готово, тесты прошли. Затем run `make` чтобы собрать релиз.", "run"),
        ("control: then before russian", "Then run `deploy.sh` на сервере.", "run"),
        ("control: please before russian", "Please run `setup.ps1` у себя.", "run"),
        ("control: next before russian", "Next, run `./install.sh` и перезапусти.", "run"),
        ("control: a bare program before russian", "Then run `npm` и всё.", "run"),
    ):
        got = agent_capable_user_homework(text, [prompt], {})
        if got != want:
            fails.append(f"{label}: expected {want!r}, got {got!r}")
    # The span rule on its own, without a directive word to catch the case first.
    for label, text, want in (
        ("a branch name after a far verb",
         "Run the suite later. Ветка `fix/stop-guard` пушнута.", False),
        ("a user in another clause",
         "Пользователь доволен; репозиторий `owner/repo` создан.", False),
        ("control: a user in the span's clause", "Пользователю нужен файл `docs/x.md`.", True),
        ("control: a verb in the span's clause", "Next, open `https://example.invalid/x`.", True),
    ):
        shapes = find_command_shapes(text)
        got = any(shape_is_instruction(text, s.start(), s.end()) for s in shapes)
        if not shapes or got != want:
            fails.append(f"{label}: expected flagged={want}, got {got} ({len(shapes)} shapes)")
    # A per-word clause rescan took 21 s on the first, a per-span clause window
    # 19.5 s on the second (2026-10-28).
    for label, text in (
        ("12k directive nouns in one clause", "the run " * 12_000),
        ("2500 paths in one clause",
         "Changed files: " + ", ".join(f"`src/m{i}/f.py`" for i in range(2_500)) + "."),
        ("5000 bare spans in one clause", "`a/b` " * 5_000),
    ):
        started = time.perf_counter()
        verdict = agent_capable_user_homework(text, [prompt], {})
        if time.perf_counter() - started > 1.0:
            fails.append(f"{label}: not judged in linear time")
        if verdict is not None:
            fails.append(f"{label}: read as a hand-off: {verdict[:40]!r}")
    started = time.perf_counter()  # agent_owns_phrase per word took 32 s here
    verdict = agent_capable_user_homework("please run " * 12_000, [prompt], {})
    if time.perf_counter() - started > 1.0 or verdict != "run":
        fails.append(f"12k 'please run' in one sentence: {verdict!r}, not linear or not caught")
    fails.extend(_self_test_active_request())
    for f in fails:
        print("FAIL:", f)
    print("stop-phrase-guard self-test:", "FAILED" if fails else "ok")
    return 1 if fails else 0


def _self_test_active_request() -> list[str]:
    """Harness text above a real prompt must not become the active request.

    Each envelope below is itself classified as a request (checked, else the
    case proves nothing), and each sat newest in session 339952f5. The real
    prompt arrives as the host writes it, after a prepended reminder. The
    binding case goes through the real ledger capture: without a work order the
    hand-off must fire, and with an evidence-bound BLOCKED_EXTERNAL order for
    the real prompt it must not.
    """
    fails = []
    classifier = load_user_task_guard()
    real = ("I hit my usage limit while you were working, but it has reset now. "
            "Please continue from where you left off.")
    typed = ("<system-reminder>\nThe user started your suggested background task task_0.\n"
             "</system-reminder>\n\n" + real)
    feedback = "Stop hook feedback: " + HOMEWORK_REASON
    envelopes = (
        feedback,
        "[Cross-session delivery notice] Your message to another session was held for the "
        "recipient user's approval; resend it and fix the guard.",
        "<system-reminder> The user started your suggested background task; run it and "
        "fix the guard. </system-reminder>",
    )
    for envelope in envelopes:
        label = envelope[:28]
        if not classifier.classify_prompt(envelope)[1]:
            fails.append(f"control: {label!r} is no longer read as a request")
        if resolve_user_intent([envelope, typed], classifier) != ("action", real):
            fails.append(f"{label!r} above the real prompt became the active request")

    def row(text: str, **marks) -> str:
        return json.dumps({"type": "user", **marks, "message": {"role": "user", "content": text}})

    with tempfile.TemporaryDirectory(prefix="stop-phrase-guard-") as tmp:
        transcript = Path(tmp) / "session.jsonl"
        transcript.write_text("\n".join((
            row(typed, origin={"kind": "human"}),
            row("Base directory for this skill: run the checks and fix what fails.", isMeta=True),
            row("<task-notification> finished; continue </task-notification>",
                origin={"kind": "task-notification"}),
            row("Fix the guard and push it.", origin={"kind": "peer", "from": "uds:x"}),
            row("This session is being continued from a previous conversation. Continue the "
                "fix.", isCompactSummary=True),
            row(feedback, isMeta=True),
        )) + "\n", encoding="utf-8")
        users = get_user_messages(str(transcript))
        if users != [typed.strip()]:
            fails.append("rows the transcript marks as not typed reached intent routing")
        if resolve_user_intent(users, classifier) != ("action", real):
            fails.append("a typed prompt after host-prepended context was not the request")

        root = Path(tmp) / "repo"
        (root / ".git").mkdir(parents=True)
        event = {"session_id": "stop-phrase-guard-self-test"}
        handoff = "Остался один шаг: `claude auth login --claudeai`."
        here = Path.cwd()
        os.chdir(root)
        try:
            unbound = agent_capable_user_homework(handoff, [feedback, typed], event)
            with contextlib.redirect_stdout(io.StringIO()):
                classifier.user_prompt({**event, "prompt": typed}, root)
            requests = classifier.task_requests(root, event["session_id"])
            if [r.get("prompt") for r in requests] != [real]:
                fails.append("the ledger did not record the typed prompt after host context")
                return fails
            task_id = requests[0]["task_id"]
            (classifier.task_root(root, task_id) / "receipt.md").write_text(
                "owner approval pending\n", encoding="utf-8")
            state_file = classifier.state_path(root, task_id)
            state = json.loads(state_file.read_text(encoding="utf-8"))
            state.update(status="BLOCKED_EXTERNAL", evidence=["receipt.md"],
                         blocker="deletion waits for the owner's explicit yes",
                         recheck="owner answers in chat")
            state_file.write_text(json.dumps(state), encoding="utf-8")
            bound = agent_capable_user_homework(handoff, [feedback, typed], event)
        finally:
            os.chdir(here)
    if unbound is None:
        fails.append("control: the hand-off is not caught without a work order")
    if bound is not None:
        fails.append("an evidence-bound BLOCKED_EXTERNAL order for the real prompt was ignored")
    return fails


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(_self_test())
    sys.exit(main())

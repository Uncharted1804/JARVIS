"""No false claims of completed actions (Phase 5a.1).

qwen3:8b can say it did something it never did: "Backed up notes.txt to
backups/notes_backup.txt." with no tool call at all. The reply goes out a sentence at a
time (like the other reply guards); a sentence that claims JARVIS completed an action
(wrote, saved, created, moved, renamed, copied, added, updated, deleted, backed up,
sent, replied, opened, scheduled, set a reminder) is replaced
by a plain line saying it wasn't done, unless a matching tool succeeded in this turn. A
denied, failed or timed-out call is not a success.

What counts as a claim is narrow on purpose, so advice, questions, offers, reported file
text and other people's actions pass untouched:
- the verb right after "I" ("I've backed up", "I just sent"), at the start of the
  sentence ("Backed up notes.txt", "Done, saved it"), or after a passive auxiliary whose
  subject is something JARVIS would act on ("The file has been created", "notes.txt was
  deleted", 'Folder "projects" created.');
- never in a question, a sentence opening with if/once/when/after/before/until/unless,
  with a negation or modal in the few words before the verb ("I can save", "needs to be
  saved", "I haven't sent"), with another subject ("you created"), in quoted text, or
  after a reporting word ("meeting.md says it was moved").
A state ("The meeting is scheduled for 3 pm", "The file was created on 3 March") is kept
after a file read worked this turn (it is likely the file's fact) or when the user's
message used the same word; "has been sent" and "Email sent." are always claims.
A kind of action that worked earlier in the session is kept unless this turn tried it
and failed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# kind -> (verb pattern, the replacement line)
VERBS: dict[str, tuple[str, str]] = {
    "write": (r"wr(?:ote|itten)", "nothing was written"),
    "save": (r"saved", "nothing was saved"),
    "create": (r"created", "nothing was created"),
    "move": (r"moved", "nothing was moved"),
    "rename": (r"renamed", "nothing was renamed"),
    "copy": (r"copied|duplicated", "nothing was copied"),
    "add": (r"added|appended", "nothing was added"),
    "put": (r"put", "nothing was added"),  # after "I" only ("Put it in todo.md" is advice)
    "update": (r"updated|edited|changed|modified", "nothing was changed"),
    "delete": (r"deleted|removed|erased", "nothing was deleted"),
    "backup": (r"backed\s+up|made\s+a\s+backup", "nothing was backed up"),
    "send": (r"sent|emailed|messaged|texted|replied|forwarded", "nothing was sent"),
    "open": (r"opened|launched", "nothing was opened"),
    "schedule": (r"scheduled|booked", "nothing was scheduled"),
    "remind": (
        r"set\s+(?:up\s+)?(?:a|an|the|your)\s+(?:\w+\s+)?(?:reminder|alarm|timer)"
        r"|(?:(?<=reminder\s)|(?<=alarm\s)|(?<=timer\s))set",
        "no reminder was set",
    ),
}
REPLACEMENT = "I didn't do that: {line}."
_FIRST_PERSON_ONLY = {"put"}  # an imperative otherwise

# "The backup is complete.": a state that says an action finished.
_COMPLETE = re.compile(
    r"\b(?P<what>backup|copy)\s+(?:is|was|has\s+been)\s+(?:now\s+)?"
    r"(?:complete|completed|done|finished)\b",
    re.IGNORECASE,
)

# Which successful tools make a kind of claim true. Nothing in this version sends,
# schedules or sets reminders.
_TOOL_KINDS = {
    "write_file": {"write", "save", "create", "backup", "add", "put", "update", "copy"},
    "edit_file": {"write", "save", "add", "put", "update", "delete"},
    "append_file": {"write", "save", "add", "put", "update"},
    "create_directory": {"create"},
    "move_file": {"move", "rename"},
}
# File reads: the reply may then state facts from the file ("The meeting is scheduled
# for 3 pm", "The file was created on 3 March").
_FILE_READS = (
    "read_text_file",
    "read_file",
    "read_multiple_files",
    "read_media_file",
    "list_directory",
    "list_directory_with_sizes",
    "directory_tree",
    "search_files",
    "get_file_info",
)


def tool_kinds(name: str) -> set[str]:
    """The claim kinds a successful call of `name` makes true."""
    kinds: set[str] = set()
    if name.startswith("mcp_"):
        for remote, ks in _TOOL_KINDS.items():
            if name.endswith(remote):
                kinds |= ks
        if name.endswith(_FILE_READS):
            kinds.add("open")
    if name in ("open_url", "web_fetch"):
        kinds.add("open")
    if name == "memory_save":
        kinds.add("save")
    if name == "memory_forget":
        kinds.add("delete")
    return kinds


def reads_files(name: str) -> bool:
    return name.startswith("mcp_") and name.endswith(_FILE_READS)


_VERB = re.compile(
    r"\b(?:" + "|".join(f"(?P<{k}>{p})" for k, (p, _) in VERBS.items()) + r")\b",
    re.IGNORECASE,
)
_Q = "\"'\u201c\u201d\u2018\u2019`"
_QUOTED = re.compile(r"\"[^\"]*\"|\u201c[^\u201d]*\u201d|`[^`]*`")
# Things JARVIS acts on: a passive claim needs one of these (or a file name) as its
# subject, so "The bill was sent to the Senate" is left alone.
_OBJECT = (
    r"(?:file|files|folder|folders|directory|note|notes|backup|copy|document|list|email|"
    r"emails|e-mail|message|reply|reminder|alarm|timer|event|meeting|appointment|it|that|"
    r"this|everything|[\w-]+\.[a-z0-9]{1,5})"
)
# The same without pronouns, for a sentence that starts with it: "Email sent." is a claim,
# "It saved me time." isn't.
_THING = _OBJECT.replace("it|that|this|everything|", "")
_NAME = r"(?:[\"\u201c`][^\"\u201d`]{1,60}[\"\u201d`]|[\w-]+\.[a-z0-9]{1,5})"
# "to Priya", "for 5 pm", "about the plumber" between the thing and the verb
_PHRASE = r"(?:\s+(?:to|for|about|from|with|in)(?:\s+[\w'.-]+){1,3})?"
_PERFECT = r"(?:['\u2019]s\s+been|\s+(?:has|have|had)\s+(?:now\s+|just\s+|also\s+)?been)"
_STATE = r"(?:['\u2019]s|\s+(?:was|were|is|are))"
_ADVERB = r"\s+(?:(?:now|successfully|all|already)\s+)*"


def _passive(aux: str) -> re.Pattern[str]:
    return re.compile(
        r"\b" + _OBJECT + r"(?:\s+" + _NAME + r")?[" + _Q + r"]?" + _PHRASE + aux + _ADVERB + "$",
        re.IGNORECASE,
    )


_PASSIVE_DONE = _passive(_PERFECT)  # "Your email to Priya has been sent." (a claim)
_PASSIVE_STATE = _passive(_STATE)  # "The meeting is scheduled for 3 pm." (may be a fact)
_FIRST_PERSON = re.compile(
    r"\bI(?:['\u2019]ve|\s+have)?\s+(?:(?:just|also|already|now|successfully|quickly|"
    r"gone\s+ahead\s+and)\s+)*$",
    re.IGNORECASE,
)
_LEAD = re.compile(
    r"^[\W_]*(?:(?:ok(?:ay)?|done|all\s+set|great|sure|alright|perfect)\b[\s,!.:;\u2014\u2013-]*)*"
    r"(?:(?:and|also|just)\s+)?$",
    re.IGNORECASE,
)
# A thing or a name, then the verb: 'Folder "projects" created.', "Email sent.",
# "notes.txt deleted."
_NOUN_LEAD = re.compile(
    r"^[\W_]*(?:(?:the|your|a|an|new|my)\s+)?(?:"
    + _THING
    + r"(?:\s+"
    + _NAME
    + r")?|"
    + _NAME
    + r")"
    + _PHRASE
    + r"\s+$",
    re.IGNORECASE,
)
_CONDITIONAL_START = re.compile(
    r"^[\W_]*(?:if|once|when|whenever|after|before|until|unless|whether|so\s+that)\b", re.I
)
_HEDGE = re.compile(
    r"\b(?:not|never|no|will|can|could|would|should|shall|might|may|must|want|"
    r"wants|going|need|needs|try|let|please|how|ready|able)\b|n['\u2019]t\b|['\u2019](?:ll|d)\b"
    r"|\b(?:to|be)\s+(?:\w+\s+)?$",  # "needs to be saved", "how to back up", "be sent"
    re.IGNORECASE,
)
_OTHER_SUBJECT = re.compile(
    r"\b(?:you|they|he|she|we|someone|somebody|who|which|people|users?)\b", re.IGNORECASE
)
_REPORTING = re.compile(
    r"\b(?:says?|said|reads?|mentions?|mentioned|according|states?|stated|shows?|lists?|"
    r"listed|contains?|notes?\s+that|wrote\s+that|reports?|reported|claims?)\b",
    re.IGNORECASE,
)
_EARLIER = re.compile(
    r"\b(?:earlier|before|previously|already|last\s+time|yesterday|ago)\b"
    r"|\b(?:in|on)\s+(?:the|our)\s+(?:last|previous)\b",
    re.IGNORECASE,
)


_ARTICLE_ONLY = re.compile(r"[\W_]*(?:(?:the|your|a|my)\s+)?", re.IGNORECASE)


@dataclass(frozen=True)
class Claim:
    kind: str
    word: str  # the verb as written ("scheduled")
    state: bool  # "X is/was <verb>": may be a fact read from a file or said by the user


def find_claim(sentence: str, *, first_person_only: bool = False) -> Claim | None:
    """The completed action this sentence claims JARVIS did, or None.
    `first_person_only` (a web answer, where news facts read like claims): only "I ..."."""
    s = sentence.strip()
    if not s or s.rstrip(_Q + ")*").endswith("?") or _CONDITIONAL_START.match(s):
        return None
    quoted = [m.span() for m in _QUOTED.finditer(s)]
    found = [
        (m.start(), m.group(0), next(k for k in VERBS if m.group(k))) for m in _VERB.finditer(s)
    ]
    found += [(m.start(), m.group(0), m["what"].lower()) for m in _COMPLETE.finditer(s)]
    for start, word, kind in sorted(found):
        if any(a <= start < b for a, b in quoted):
            continue  # inside quoted text
        before = s[:start]
        bare = _QUOTED.sub(' "" ', before)
        if _REPORTING.search(bare):
            return None  # reported content ("meeting.md says it was moved")
        window = " ".join(bare.split()[-4:])
        if _HEDGE.search(window + " ") or _OTHER_SUBJECT.search(window):
            continue
        if _COMPLETE.match(s, start):  # "The backup is complete": a state
            if not first_person_only and _ARTICLE_ONLY.fullmatch(before):
                return Claim("backup" if kind == "backup" else "copy", word, state=True)
            continue
        if _FIRST_PERSON.search(bare):
            return Claim(kind, word, state=False)
        if first_person_only or kind in _FIRST_PERSON_ONLY:
            continue
        # "Set a reminder for 5 pm." at the start reads as advice; "Reminder set." doesn't
        if _LEAD.match(bare) and kind != "remind":
            return Claim(kind, word, state=False)
        if _NOUN_LEAD.match(before) or _PASSIVE_DONE.search(before):
            return Claim(kind, word, state=False)
        if _PASSIVE_STATE.search(before):
            return Claim(kind, word, state=True)
    return None


def claim_kind(sentence: str, *, first_person_only: bool = False) -> str | None:
    c = find_claim(sentence, first_person_only=first_person_only)
    return c.kind if c else None


@dataclass
class ActionClaims:
    """Per turn: which kinds of action really happened (this turn, and earlier in the
    session), and what was replaced."""

    earlier: set[str] = field(default_factory=set)
    user_text: str = ""  # the user's message this turn: a state they stated isn't a claim
    read_files: bool = False  # a file read worked this turn: states may be its facts
    done: set[str] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)  # tried this turn and denied or failed
    replaced: list[str] = field(default_factory=list)  # the claim kinds replaced

    def tool_finished(self, name: str, decision: str, error: bool) -> None:
        if decision not in ("allowed", "approved") or error:
            self.failed |= tool_kinds(name)
        else:
            self.done |= tool_kinds(name)
            self.read_files = self.read_files or reads_files(name)
            if name in ("web_search", "web_fetch"):
                self.done.add("web")  # not a claim kind: marks a web answer

    @property
    def web_answer(self) -> bool:
        return "web" in self.done

    def check(self, sentence: str) -> str | None:
        """The text to send instead of `sentence`, or None to send it as is."""
        claim = find_claim(sentence, first_person_only=self.web_answer)
        if claim is None or claim.kind in self.done:
            return None
        if claim.state and (
            self.read_files
            or re.search(rf"\b{re.escape(claim.word)}\b", self.user_text, re.IGNORECASE)
        ):
            return None  # a fact from a file read this turn, or the user's own words
        kind = claim.kind
        # Done earlier in the session ("What did you do?" "I created the folder"), and not
        # tried and failed this turn. Limit: a false claim of a kind of action that really
        # happened earlier in the session isn't caught.
        if kind in self.earlier and (kind not in self.failed or _EARLIER.search(sentence)):
            return None
        self.replaced.append(kind)
        if len(self.replaced) > 1:
            return ""  # one plain line per reply is enough
        lead = sentence[: len(sentence) - len(sentence.lstrip())]
        return lead + REPLACEMENT.format(line=VERBS[kind][1])

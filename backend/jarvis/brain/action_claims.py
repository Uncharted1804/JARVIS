"""No false claims of completed actions (Phase 5a.1).

qwen3:8b can say it did something it never did: "Backed up notes.txt to
backups/notes_backup.txt." with no tool call at all. The reply goes out a sentence at a
time (like the other reply guards); a sentence that claims JARVIS completed an action
(wrote, saved, created, moved, deleted, backed up, sent, opened, scheduled) is replaced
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
A claim that points back ("earlier", "already", "before") is kept when the session did
that kind of action in an earlier turn.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# kind -> (verb pattern, past participle for the replacement line)
VERBS: dict[str, tuple[str, str]] = {
    "write": (r"wr(?:ote|itten)", "written"),
    "save": (r"saved", "saved"),
    "create": (r"created", "created"),
    "move": (r"moved", "moved"),
    "delete": (r"deleted|removed|erased", "deleted"),
    "backup": (r"backed\s+up|made\s+a\s+backup", "backed up"),
    "send": (r"sent|emailed|messaged|texted", "sent"),
    "open": (r"opened|launched", "opened"),
    "schedule": (r"scheduled|booked", "scheduled"),
}

# Which successful tools make a kind of claim true. A file write covers "saved",
# "created" and "backed up"; nothing in this version sends or schedules.
_FILE_WRITES = ("write_file", "edit_file", "append_file", "create_directory", "move_file")
_FILE_READS = ("read_text_file", "read_file", "list_directory", "directory_tree")


def tool_kinds(name: str) -> set[str]:
    """The claim kinds a successful call of `name` makes true."""
    kinds: set[str] = set()
    if name.startswith("mcp_") and name.endswith(_FILE_WRITES):
        kinds |= {"write", "save", "create", "backup"}
        if name.endswith("move_file"):
            kinds.add("move")
    if name in ("open_url", "web_fetch") or (
        name.startswith("mcp_") and name.endswith(_FILE_READS)
    ):
        kinds.add("open")
    if name == "memory_save":
        kinds.add("save")
    if name == "memory_forget":
        kinds.add("delete")
    return kinds


REPLACEMENT = "I didn't do that: nothing was {pp}."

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
    r"e-mail|message|reminder|event|meeting|appointment|it|that|this|everything|"
    r"[\w-]+\.[a-z0-9]{1,5})"
)
_AUX = (
    r"(?:['\u2019]s|\s+(?:has|have|had)\s+(?:now\s+|just\s+|also\s+)?been"
    r"|\s+(?:was|were|is|are))"
)
_PASSIVE = re.compile(
    r"\b" + _OBJECT + r"[" + _Q + r"]?" + _AUX + r"\s+(?:now\s+|successfully\s+|all\s+)?$",
    re.IGNORECASE,
)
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
# A name or quoted thing, then the verb: 'Folder "projects" created.', "notes.txt deleted."
_NOUN_LEAD = re.compile(
    r"^[\W_]*(?:(?:the|your|a|an|new)\s+)?(?:" + _OBJECT + r"\s+)?"
    r"(?:[\"\u201c`][^\"\u201d`]{1,60}[\"\u201d`]|[\w-]+\.[a-z0-9]{1,5})"
    r"(?:\s+(?:has\s+been|was|is))?\s+$",
    re.IGNORECASE,
)
_CONDITIONAL_START = re.compile(
    r"^[\W_]*(?:if|once|when|whenever|after|before|until|unless|whether|so\s+that)\b", re.I
)
_HEDGE = re.compile(
    r"\b(?:not|never|no|will|can|could|would|should|shall|might|may|must|to|be|want|"
    r"wants|going|need|needs|try|let|please|how|ready|able)\b|n['\u2019]t\b|['\u2019](?:ll|d)\b",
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


def claim_kind(sentence: str, *, first_person_only: bool = False) -> str | None:
    """The kind of completed action this sentence claims JARVIS did, or None.
    `first_person_only` (a web answer, where news facts read like claims): only "I ..."."""
    s = sentence.strip()
    if not s or s.rstrip(_Q + ")*").endswith("?") or _CONDITIONAL_START.match(s):
        return None
    quoted = [m.span() for m in _QUOTED.finditer(s)]
    for m in _VERB.finditer(s):
        if any(a <= m.start() < b for a, b in quoted):
            continue  # inside quoted text
        before = s[: m.start()]
        bare = _QUOTED.sub(' "" ', before)
        if _REPORTING.search(bare):
            return None  # reported content ("meeting.md says it was moved")
        window = " ".join(bare.split()[-4:])
        if _HEDGE.search(window) or _OTHER_SUBJECT.search(window):
            continue
        kind = next(k for k in VERBS if m.group(k))
        if _FIRST_PERSON.search(bare):
            return kind
        if first_person_only:
            continue
        if _LEAD.match(bare) or _NOUN_LEAD.match(before) or _PASSIVE.search(before):
            return kind
    return None


@dataclass
class ActionClaims:
    """Per turn: which kinds of action really happened (this turn, and earlier in the
    session), and what was replaced."""

    earlier: set[str] = field(default_factory=set)
    done: set[str] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)  # tried this turn and denied or failed
    replaced: list[str] = field(default_factory=list)  # the claim kinds replaced

    def tool_finished(self, name: str, decision: str, error: bool) -> None:
        if decision not in ("allowed", "approved") or error:
            self.failed |= tool_kinds(name)
        else:
            self.done |= tool_kinds(name)
            if name in ("web_search", "web_fetch"):
                self.done.add("web")  # not a claim kind: marks a web answer

    @property
    def web_answer(self) -> bool:
        return "web" in self.done

    def check(self, sentence: str) -> str | None:
        """The text to send instead of `sentence`, or None to send it as is."""
        kind = claim_kind(sentence, first_person_only=self.web_answer)
        if kind is None or kind in self.done:
            return None
        # Done earlier in the session ("What did you do?" "I created the folder"), and not
        # tried and failed this turn. Limit: a false claim of a kind of action that really
        # happened earlier in the session isn't caught.
        if kind in self.earlier and (kind not in self.failed or _EARLIER.search(sentence)):
            return None
        self.replaced.append(kind)
        if len(self.replaced) > 1:
            return ""  # one plain line per reply is enough
        lead = sentence[: len(sentence) - len(sentence.lstrip())]
        return lead + REPLACEMENT.format(pp=VERBS[kind][1])

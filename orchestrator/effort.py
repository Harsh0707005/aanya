"""How much work a request deserves.

Measured over three weeks of real use (2026-10-15): the median wait for an
answer was 42 s, and plain status questions ("what is the status?", "is it
stuck") took a median of 66 s and 8 tool calls, because aanya investigated
servers and logs herself instead of reading the task list. Quick questions
answered in 5-10 s. Most of the wait was work nobody asked for.

Production assistants handle this the same way: effort follows the request.
ChatGPT routes a simple message to a fast path and goes to a reasoning model
when the user says "think hard"; Anthropic and OpenAI both expose an effort
setting chosen per request. aanya does the same in two layers:

1. `assess(query)` reads the user's own words, deterministically, and returns
   one of three levels:

       quick     the user asked for a short/brief/quick answer
       standard  the default: do what is needed to answer well, nothing more
       deep      the user asked for depth THIS time ("in detail", "research",
                 "thorough", "everything", "all info", "double-check"...)

   A standing preference in memory ("always be thorough with X") is judged by
   the model, since whether a remembered preference applies to *this* request
   is a question of meaning, not of matching words. The level line it gets
   says so.

2. `EffortWatch` (wired into core._run_loop) counts tool calls on a run that
   was not asked to go deep and, past a threshold, reminds aanya to answer
   with what she has and offer to dig further. A reminder, never a refusal:
   some ordinary requests really do need many calls, and the model judges
   that once it is told.

Nothing here knows about any particular task, site or tool.
"""

from __future__ import annotations

import re

QUICK, STANDARD, DEEP = "quick", "standard", "deep"

# The user's own words asking for depth. Kept to phrasings that mean "go
# further than usual", not ordinary verbs ("check", "find") that every request
# uses.
_DEEP_RE = re.compile(
    r"\b("
    r"in[ -]?depth|in (?:great |full |more )?detail|detailed|thorough(?:ly)?|deep[ -]?dive"
    r"|research|investigate|comprehensive(?:ly)?|exhaustive(?:ly)?|extensive(?:ly)?"
    r"|(?:check|analy[sz]e|look (?:at|into)|go (?:through|over)|cover|research|find|tell me) everything"
    r"|every single|all (?:the )?(?:info|information|details|data)"
    r"|full (?:analysis|report|breakdown|audit|picture|review)|audit|analy[sz]e (?:everything|all|fully|properly)"
    r"|leave no stone|double[ -]?check|triple[ -]?check|verify (?:everything|all|thoroughly)"
    r"|be thorough|go deep|dig (?:deep|into)|carefully|step by step"
    r")\b",
    re.I,
)
# The user asking for less than usual.
_QUICK_RE = re.compile(
    r"\b("
    r"quick(?:ly)?|brief(?:ly)?|short answer|in short|tl;?dr|one line|one word|just (?:tell|say|give)"
    r"|yes or no|real quick|roughly|ballpark|no need to (?:check|verify|research|dig)"
    r"|don'?t (?:check|verify|research|dig|go deep)"
    r")\b",
    re.I,
)
# A brief written by the manager can say its depth outright.
_BRIEF_DEPTH_RE = re.compile(r"\bdepth\s*:\s*(quick|standard|deep)\b", re.I)


def assess(query: str) -> str:
    """The effort level the request's own words ask for. A request that asks
    for both (e.g. "quickly but thoroughly") goes deep: doing too little is
    the worse mistake when the user named depth at all."""
    text = query or ""
    m = _BRIEF_DEPTH_RE.search(text)
    if m:
        return m.group(1).lower()
    if _DEEP_RE.search(text):
        return DEEP
    if _QUICK_RE.search(text):
        return QUICK
    return STANDARD


# The shape of a chat reply, repeated next to the request itself. The full
# rules are in prompts/writing_style.md, but deep in a long prompt they were
# followed loosely: measured over 16 everyday messages, replies averaged 191
# words. Stated here, beside the question, they hold (about 80 words). Lists,
# small tables and bold are wanted where they make a reply quicker to skim.
_REPLY_SHAPE = (
    "Your reply: talk, don't write a document. Answer in the first sentence. Under about 100 words "
    "(150 if they asked for a plan or a comparison) unless they asked for depth or for a piece of "
    "writing. Make it easy to skim: a short list for steps or up to four options, a small table for a "
    "side-by-side comparison, bold on the key words; plain sentences for a single idea. No headings, "
    "and formatting must not add length. One example at most. Keep the one catch they would regret not knowing, "
    "drop background, alternatives and caveats that don't change what they should do. If there is "
    "more worth having, name it in a few words at the end instead of including it."
)

_GUIDANCE = {
    QUICK: (
        "Effort for this request: QUICK — the user asked for a fast, short answer. Answer "
        "from what you already know or with the single most direct tool call. Reply in a "
        "sentence or two. Don't verify, don't explore alternatives, don't start helpers."
    ),
    STANDARD: (
        "Effort for this request: STANDARD — the user did not ask you to go deep. Do the "
        "smallest amount of work that answers what was actually asked, then answer. Don't "
        "add checks, research, extra sources, or side tasks nobody asked for, and keep the "
        "reply as short as the answer allows. A live figure (a rate, a price, the weather) "
        "from one working source IS the answer — give it, say where it came from, and don't "
        "cross-check it against other sources unless the person asked for a comparison or "
        "that source failed. Keep the "
        "reply as short as the answer allows. If you made an assumption or there is clearly "
        "more worth doing, say so in one line and offer it (\"I checked X — want me to also "
        "look at Y?\") instead of doing it. Go further only if (a) a memory above shows the "
        "user wants thoroughness for this kind of request, or (b) getting it wrong would be "
        "costly or hard to undo (sending, deleting, paying, changing servers or someone "
        "else's data) — then check what that risk needs, no more. "
        + _REPLY_SHAPE
    ),
    DEEP: (
        "Effort for this request: DEEP — the user asked for depth this time. Be thorough: "
        "cover the sources and angles the request implies and verify what matters. Still "
        "stay on what was asked; depth is not license to wander into unrelated work."
    ),
}


def guidance(level: str) -> str:
    return _GUIDANCE.get(level, _GUIDANCE[STANDARD])


# Tool calls before a reminder, by (level, worker?). A foreground turn is
# someone waiting for an answer; a worker is already in the background.
_THRESHOLDS = {
    (QUICK, False): (2, 5),
    (STANDARD, False): (6, 14),
    (QUICK, True): (5, 12),
    (STANDARD, True): (20, 45),
}


_DEEP_SEARCHES = (20, 32)
_SEARCH_CAP = {QUICK: 10, STANDARD: 24, DEEP: 44}


class EffortWatch:
    """Counts tool calls in a run that was not asked to go deep and hands back
    at most two reminders (soft, then firmer). In a deep run only searching is
    counted, against a much higher limit: asked to research three scooters, one
    made 98 searches over seven minutes (2026-12-15), most of them long after it
    could have answered."""

    def __init__(self, level: str, worker: bool):
        self.level = level
        self.limits = _THRESHOLDS.get((level, worker)) or _DEEP_SEARCHES
        self.deep = level == DEEP
        self.calls = 0
        self.searches = 0
        self.stage = 0
        self.pending: str | None = None

    def note(self, call) -> None:
        if not self.limits:
            return
        if getattr(call, "name", "") in _BOOKKEEPING:
            return
        if self.deep and getattr(call, "name", "") != "web_search":
            return
        self.calls += 1
        soft, firm = self.limits
        if self.deep:
            if (self.stage, self.calls >= (soft, firm)[min(self.stage, 1)]) in ((0, True), (1, True)):
                self.stage += 1
                self.pending = (
                    f"Note: {self.calls} searches so far. That is enough for a thorough answer to most questions. "
                    + ("Work out what is still missing that would change the conclusion, get only that in one more "
                       "round, then write the result." if self.stage == 1 else
                       "Stop searching and write the result now, saying plainly what you could not confirm.")
                )
            return
        if self.stage == 0 and self.calls >= soft:
            self.stage = 1
            self.pending = (
                f"Note: you have made {self.calls} tool calls on a request the user did not ask "
                "you to go deep on. If what you have already answers the question, stop and "
                "answer now; mention in one line what else you could check and offer it. "
                "Continue only if the answer genuinely isn't there yet."
            )
        elif self.stage == 1 and self.calls >= firm:
            self.stage = 2
            self.pending = (
                f"Note: {self.calls} tool calls now. The user is waiting and did not ask for an "
                "exhaustive job. Give your answer with what you have found so far, say plainly "
                "what is still unknown, and offer to continue."
            )

    def check(self, call) -> str | None:
        """A search past any useful number is answered without running. The
        notes above slowed a runaway (98 searches to 63) but did not end it."""
        if getattr(call, "name", "") != "web_search" or not self.limits:
            return None
        self.searches += 1
        cap = _SEARCH_CAP.get(self.level, 30)
        if self.searches <= cap:
            return None
        return (f"refused: {cap} searches is the limit for one piece of work, and you have them all. Write the result now from "
                "what you found, and say in a line what you could not confirm.")

    def take(self) -> str | None:
        note, self.pending = self.pending, None
        return note


# Calls that are bookkeeping rather than work: they don't make anyone wait.
_BOOKKEEPING = {"get_tool_schema", "task_note", "task_progress", "remember", "site_note", "app_note"}

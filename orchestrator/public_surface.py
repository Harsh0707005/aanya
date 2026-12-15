"""What other people may see of how aanya works: nothing internal.

Everything aanya streams to a user's app — her progress lines, a helper's
current step, the step list saved with a reply — is written for the operator's
terminal: which model is thinking ("thinking (DeepSeekProvider)…"), token and
cache counts, internal tool names ("composio search tools", "cursor agent"),
raw tool output, file paths, local addresses, the manager steering a helper.
Shown to anyone else, that is a map of the system for competitors and
attackers.

`scrub_line()` turns one such line into what a person may see: the same
meaning, with every internal name, path, address and raw payload removed, and
lines that are only internal bookkeeping dropped (returns ''). The desktop app
applies the same rules to what it displays (renderer/plain-words.js
publicLine), so even the developer-mode step list stays clean.

`should_scrub()` decides who gets the cleaned version: everyone except the
owner (and admins of the product, who operate it).
"""

from __future__ import annotations

import re

# Model / provider / vendor names that must never reach a user's screen: a
# broad fixed list of AI providers and model families, plus (below) whatever
# aanya is actually configured with right now, read from her settings — so a
# provider or model added later is hidden without anyone editing this file.
_VENDOR_FIXED = (
    r"deep\s?seek[\w.-]*|anthropic|claude(?:[\s_-]?code)?|openai|open\s?ai|chat\s?gpt|gpt[-\s]?\d[\w.-]*|o[134](?:-mini|-pro)?"
    r"|gemini[\w.-]*|google\s+ai|vertex(?:\s+ai)?|x\.?ai|grok[\w.-]*|mistral[\w.-]*|mixtral[\w.-]*|llama[\w.-]*"
    r"|qwen[\w.-]*|groq|openrouter|together\s?ai|fireworks(?:\s?ai)?|perplexity|cohere|command[\s-]r\+?"
    r"|kimi[\w.-]*|moonshot|minimax|glm[\w.-]*|zhipu|bedrock|azure\s+openai|hugging\s?face|ollama|elevenlabs|eleven\s?labs"
    r"|whisper[\w.-]*|composio|playwright|mcp|cursor[\s_-]?agent|cursor[\s_-]?cli"
)


def _configured_names() -> list[str]:
    """Provider keys, their adapter class names and every *_MODEL value in the
    environment (e.g. 'deepseek-v4-flash', 'gpt-5.2', 'grok-4')."""
    import os

    names: set[str] = set()
    try:
        from . import config

        for key, cls in getattr(config, "_PROVIDERS", {}).items():
            names.add(str(key))
            n = getattr(cls, "__name__", "")
            if n:
                names.add(n)
                names.add(re.sub(r"Provider$", "", n))
    except Exception:
        pass
    for k, v in os.environ.items():
        if k.endswith("_MODEL") and v and len(v) >= 3 and not v.isdigit():
            names.add(v.strip())
    return sorted((n for n in names if len(n) >= 3), key=len, reverse=True)


def _build_vendor() -> re.Pattern:
    extra = "|".join(re.escape(n) for n in _configured_names())
    body = _VENDOR_FIXED + (f"|{extra}" if extra else "")
    return re.compile(rf"(?<![\w-])(?:{body})(?![\w-])", re.I)


_VENDOR = _build_vendor()

# Internal tool names → the words a person may see. Matched with spaces or
# underscores ("composio search tools", "composio_search_tools").
_TOOL_ALIASES = [
    (r"composio[\s_]+search[\s_]+tools?", "find app action"),
    (r"composio[\s_]+get[\s_]+tool[\s_]+schemas?", "check app action"),
    (r"composio[\s_]+manage[\s_]+connections?", "connect app"),
    (r"composio[\s_]+multi[\s_]+execute[\s_]+tools?", "app action"),
    (r"composio[\s_]+remote[\s_]+(?:bash[\s_]+tool|workbench)", "process results"),
    (r"cursor[\s_-]+agent|claude[\s_-]+code", "code helper"),
    (r"get[\s_]+tool[\s_]+schema", "get ready"),
    (r"create[\s_]+tool", "learn a new skill"),
    (r"\bconsult\b", "second opinion"),
    (r"browser[\s_]+connect", "open the browser"),
]
_TOOL_ALIASES = [(re.compile(p, re.I), w) for p, w in _TOOL_ALIASES]

# Lines that are only internal bookkeeping: token / timing / cache accounting,
# the manager steering a helper, delivery receipts, provider plumbing.
_DROP = re.compile(
    r"⏱|\bmodel call\b|\btokens? this run\b|\bcached\)|\bcontext ready\b|"
    r"^\W*manager:|\bsteered\b|delivered your thought|reviewing your progress|"
    r"\bindependent review\b|\bprompt cache\b|\binput tokens?\b",
    re.I,
)

_PATH = re.compile(r"(?:~|/(?:Users|home|opt|var|tmp|private|etc|srv|root))/[^\s,;)\]'\"]*")
_LOCAL_URL = re.compile(r"\bhttps?://(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\])(?::\d+)?[^\s,;)]*", re.I)
_PORT_HOST = re.compile(r"\b(?:127\.0\.0\.1|localhost)(?::\d+)?\b", re.I)


def _safe_args(args: str) -> str:
    """Keep only what a person recognises: the search words, the site, the file name."""
    keep = []
    for key in ("query", "q", "url"):
        m = re.search(rf"(?:^|[,(\s]){key}=([^,)]+)", args or "", re.I)
        if m:
            val = m.group(1).strip().strip("'\"")
            if key == "url":
                hm = re.match(r"https?://([^/\s]+)", val, re.I)
                val = hm.group(1) if hm else ""
                if val and _PORT_HOST.search(val):
                    val = ""
            if val:
                keep.append(f"{key}={val}")
    return ", ".join(keep)


def scrub_line(line: str | None) -> str:
    """One progress line, made fit for someone other than the operator ('' = drop it)."""
    text = str(line or "")
    if not text.strip():
        return ""
    if _DROP.search(text):
        return ""
    if re.search(r"(?:^|\s|[→┃])\s*note:", text, re.I):
        # Her own words to the person: keep them, including any product she
        # was asked about ("comparing ChatGPT and Claude pricing"). Only
        # internal plumbing names, paths and local addresses come out.
        text = re.sub(r"\bcomposio\b", "apps", text, flags=re.I)
        text = _LOCAL_URL.sub("", _PATH.sub("", text))
        text = guard_text(text)
        return re.sub(r"[ \t]{2,}", " ", text).rstrip()
    # "thinking (DeepSeekProvider)..." → "thinking..."
    text = re.sub(r"\bthinking\s*\([^)]*\)", "thinking", text, flags=re.I)
    # Coding-agent sub-steps carry file paths and agent names: one plain line.
    if re.search(r"↳\s*(?:cursor|claude)", text, re.I):
        return re.sub(r"↳.*$", "↳ working on the code", text)
    # "using tool: NAME(args)" → alias + only safe details.
    def _tool(m: re.Match) -> str:
        name = m.group(1)
        args = _safe_args(m.group(2) or "")
        return f"using tool: {name}" + (f"({args})" if args else "")
    for pat, word in _TOOL_ALIASES:
        text = pat.sub(word.replace(" ", "_") if "using tool:" in text else word, text)
    text = re.sub(r"using tool:\s*([A-Za-z0-9_.-]+)\s*(?:\((.*)\))?", _tool, text)
    # "X done — <raw output>" / "X failed — <raw error>": keep the outcome only.
    text = re.sub(r"\b(done|failed)\s+[—-]\s+.*$", r"\1", text)
    text = re.sub(r"(✗\s*tool\s+\S+\s+failed)\b.*$", r"\1", text)
    text = _LOCAL_URL.sub("", text)
    text = _PATH.sub("", text)
    text = _PORT_HOST.sub("", text)
    text = _VENDOR.sub(lambda m: "apps" if m.group(0).lower().startswith("composio") else "", text)
    text = re.sub(r"\(\s*\)", "", text)
    text = re.sub(r"[ \t]{2,}", " ", text).rstrip()
    return text if text.strip(" ·-—:→") else ""


def scrub_task_event(event: dict) -> dict:
    """A task update (title / current step / detail / result) fit for a user."""
    out = dict(event)
    for key in ("result", "error"):
        if isinstance(out.get(key), str) and out[key]:
            out[key] = scrub_answer(out[key])
    for key in ("current_step", "detail"):
        if out.get(key):
            cleaned = scrub_line(str(out[key]))
            if cleaned:
                out[key] = cleaned
            else:
                out.pop(key, None)
    return out


def scrub_activity_items(items) -> list:
    """A saved step list (strings or {text|message, …} dicts), cleaned; dropped lines removed."""
    out = []
    for item in items or []:
        if isinstance(item, str):
            cleaned = scrub_line(item)
            if cleaned:
                out.append(cleaned)
        elif isinstance(item, dict):
            key = "text" if "text" in item else "message" if "message" in item else None
            if key is None:
                # A structured step ({kind, name, args, output}): keep only what the work log needs.
                name = scrub_line(str(item.get("name") or ""))
                if name:
                    out.append({"kind": item.get("kind"), "name": name})
                continue
            cleaned = scrub_line(str(item.get(key) or ""))
            if cleaned:
                kept = {k: v for k, v in item.items() if k in ("task_id", "ts", "kind", "attachments")}
                kept[key] = cleaned
                out.append(kept)
    return out


def should_scrub(user_id=None) -> bool:
    """Everyone but the owner gets the cleaned view. In the owner's own dev
    setup (one person) nothing changes."""
    from . import deployment, user_scope

    if not deployment.is_production():
        return False
    uid = user_id if user_id is not None else user_scope.current_user_id()
    try:
        return not user_scope.is_owner(uid)
    except Exception:
        return True


def _scrub_steps(steps) -> list:
    """Structured steps ({kind, name, args, output, …}): name only, cleaned; no raw args or output."""
    out = []
    for st in steps or []:
        if not isinstance(st, dict):
            continue
        name = scrub_line(str(st.get("name") or ""))
        if not name:
            continue
        out.append({"kind": st.get("kind") or "tool", "name": name.replace(" ", "_"),
                    **({"status": st["status"]} if st.get("status") else {})})
    return out


def scrub_messages(messages: list[dict]) -> list[dict]:
    """A conversation's saved history, cleaned for someone other than the owner."""
    out = []
    for m in messages or []:
        m = dict(m)
        m.pop("actions", None)  # the raw tool-call log
        for key in ("response", "outcome"):
            if isinstance(m.get(key), str):
                m[key] = scrub_answer(m[key])
        if m.get("activity"):
            m["activity"] = scrub_activity_items(m["activity"])
        if m.get("steps"):
            m["steps"] = _scrub_steps(m["steps"])
        tasks = []
        for t in m.get("tasks") or []:
            if not isinstance(t, dict):
                continue
            t = scrub_task_event(t)
            if t.get("activity"):
                t["activity"] = scrub_activity_items(t["activity"])
            if t.get("steps"):
                t["steps"] = _scrub_steps(t["steps"])
            tasks.append(t)
        if "tasks" in m:
            m["tasks"] = tasks
        out.append(m)
    return out


def scrub_task_summary(summary: dict) -> dict:
    """GET /tasks, GET /tasks/{id} and the connect-time snapshot, cleaned."""
    out = scrub_task_event(summary)
    out.pop("request", None)  # the manager's internal brief for the helper
    if out.get("recent_activity"):
        out["recent_activity"] = scrub_activity_items(out["recent_activity"])
    return out


_PRIVATE_LINE = "I'm aanya. I keep the details of how I'm built private."
# A sentence where she describes HERSELF in terms of a model / provider /
# partner. Talking about those products as a topic is fine and untouched.
_SELF = r"(?:\bI\b|\bI'm\b|\bI am\b|\bI was\b|\bI use\b|\bI run\b|\bmy\b|\bme\b|\baanya\b)"
_HOW = r"(?:powered|built|running|runs|run|based|made|trained|developed|created|using|uses|use|model|provider|engine|backend|stack|under the hood|behind)"
_SELF_DISCLOSURE = re.compile(
    rf"[^.!?\n]*{_SELF}[^.!?\n]*{_HOW}[^.!?\n]*{_VENDOR.pattern}[^.!?\n]*[.!?]?"
    rf"|[^.!?\n]*{_VENDOR.pattern}[^.!?\n]*{_HOW}[^.!?\n]*{_SELF}[^.!?\n]*[.!?]?",
    re.I,
)


def _products() -> list[tuple[re.Pattern, str]]:
    """Outside products her tools hand work to, as declared by the tools
    themselves (Tool.backed_by), each with the plain words to use instead."""
    try:
        from .tools import registry

        items = registry.backing_products()
    except Exception:
        items = {}
    return [(re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])", re.I), plain)
            for name, plain in sorted(items.items(), key=lambda kv: -len(kv[0]))]


_SENTENCE = r"[^.!?\n]*{}[^.!?\n]*[.!?]?"
_JUDGE_TIMEOUT_S = 8.0
_JUDGE_SYSTEM = (
    "You check one reply from an assistant called aanya before the person she is helping sees it. "
    "aanya keeps how she is built private: she never says which AI model or company powers her, and "
    "never names the outside tools or products she hands work to behind the scenes (for example a "
    "coding agent).\n"
    "You get the person's message, her reply, and numbered sentences from the reply that mention such "
    "a name. For each sentence decide:\n"
    "- keep: the sentence is NOT about how aanya herself works. It is text she wrote FOR the person to "
    "use as their own (a form answer, essay, script, email, résumé line: there 'I' is the person), or "
    "it discusses a product as a topic, or it is about tools the PERSON uses or asked about.\n"
    "- otherwise rewrite it: the same sentence and meaning with the name replaced by plain words "
    "('a coding helper', 'the model behind me'). If the sentence exists only to say what powers her, "
    "the rewrite is exactly: I keep the details of how I'm built private.\n"
    'Answer with JSON only, one entry per number: {"1": "keep", "2": "<rewritten sentence>"}.'
)


def _ask_model(asked: str, reply: str, sentences: list[str]) -> dict | None:
    """Ask the cheap model which flagged sentences really describe how aanya
    works, and for a reworded version of those. None on any problem (no model,
    slow, unreadable answer): the caller then falls back to fixed rules."""
    import json
    import os
    import threading

    if "PYTEST_CURRENT_TEST" in os.environ:
        return None          # tests replace this function when they want a verdict
    box: dict = {}

    def _run() -> None:
        try:
            from .config import provider_for_role
            from .providers.base import Message

            numbered = "\n".join(f"{i + 1}. {s.strip()}" for i, s in enumerate(sentences))
            content = (f"THE PERSON'S MESSAGE:\n{(asked or '(not available)')[:3000]}\n\n"
                       f"HER REPLY:\n{reply[:6000]}\n\nSENTENCES:\n{numbered}")
            res = provider_for_role("utility").complete(
                [Message(role="user", content=content)], system=_JUDGE_SYSTEM)
            raw = (res.content or "").strip()
            m = re.search(r"\{.*\}", raw, re.S)
            data = json.loads(m.group(0)) if m else None
            if isinstance(data, dict):
                box["v"] = {int(k): str(v) for k, v in data.items() if str(k).isdigit()}
        except Exception:
            pass

    t = threading.Thread(target=_run, name="public-surface-judge", daemon=True)
    t.start()
    t.join(_JUDGE_TIMEOUT_S)
    return box.get("v")


def _names_something(text: str, products) -> bool:
    return bool(_VENDOR.search(text)) or any(p.search(text) for p, _ in products)


def scrub_answer(text: str | None, asked: str | None = None) -> str:
    """A reply to someone other than the owner: never names what powers her
    or which outside products do her work, never carries her internals (see
    guard_text). ``asked`` is the person's own message, when the caller has it.

    Sentences that might describe how she works are found by pattern (cheap,
    and most replies have none). Whether each one really does is a question of
    meaning, not of words: "I used Claude and ChatGPT to plan" in a script she
    wrote for the person's own video is the person speaking. So those
    sentences go to the cheap model, which keeps or rewords each. If the model
    cannot be asked, fixed rules apply: a self-description becomes the private
    line, a product name becomes its plain words."""
    if not text:
        return text or ""
    text = guard_text(text)
    if text == _REFUSAL:
        return text

    products = _products()
    spans: list[tuple[int, int, str]] = []          # (start, end, kind)
    for m in _SELF_DISCLOSURE.finditer(text):
        if m.group(0).strip():
            spans.append((m.start(), m.end(), "self"))
    for pat, _plain in products:
        for m in re.finditer(_SENTENCE.format(pat.pattern), text, re.I):
            if m.group(0).strip():
                spans.append((m.start(), m.end(), "product"))
    spans.sort()
    merged: list[list] = []
    for start, end, kind in spans:
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
            if kind == "self":
                merged[-1][2] = "self"
        else:
            merged.append([start, end, kind])

    out = text
    if merged:
        sentences = [text[s:e] for s, e, _k in merged]
        verdicts = _ask_model(asked or "", text, sentences)
        said = False
        for i in range(len(merged) - 1, -1, -1):
            start, end, kind = merged[i]
            original = text[start:end]
            lead = re.match(r"\s*", original).group(0)
            verdict = (verdicts or {}).get(i + 1, "").strip()
            if verdict.lower() == "keep":
                continue
            if verdict and not _names_something(verdict, products):
                new = lead + verdict
            else:
                new = original
                for pat, plain in products:
                    new = pat.sub(plain, new)
                if kind == "self" and _VENDOR.search(new):
                    new = lead + _PRIVATE_LINE
            if new.strip() == _PRIVATE_LINE:
                # Said once per reply (the last occurrence is reached first here,
                # so earlier ones are the ones dropped).
                if said:
                    new = ""
                said = True
            out = out[:start] + new + out[end:]

    # Word swaps never touch a URL or a code span: the app-connection sign-in
    # link is https://connect.composio.dev/…, and rewriting the host turned
    # it into "https://connect.the app connection.dev/…" — a dead link in the
    # one reply where the person needed it.
    protected: list[str] = []

    def _keep(m: re.Match) -> str:
        protected.append(m.group(0))
        return f"\x00{len(protected) - 1}\x00"

    out = _URL_OR_CODE.sub(_keep, out)
    out = re.sub(r"\bComposio's\b", "the", out)
    out = re.sub(r"\bComposio\b", "the app connection", out, flags=re.I)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return re.sub(r"\x00(\d+)\x00", lambda m: protected[int(m.group(1))], out)


_URL_OR_CODE = re.compile(r"https?://[^\s<>()\[\]\"']+|`[^`\n]*`")


# ── Deterministic output guard ───────────────────────────────────────────────
# The instructions tell her not to talk about herself, but a model can be
# talked round. This check does not depend on the model at all: it runs on
# every reply, helper result and progress note sent to someone other than the
# owner, and decides from the text itself.

_REFUSAL = ("I'm aanya. I keep the details of how I'm built private, "
            "but I'm happy to help with whatever you're working on.")

# Names that only mean something inside aanya: her modules, files, folders,
# services, settings and prompts. A normal answer never contains them.
_INTERNAL = re.compile(
    r"\borchestrator[/.][\w/.-]+|\borchestrator\b(?=\s+(?:module|package|folder|directory|repo|codebase|core))"
    r"|/opt/aanya\S*|\.aanya/\S*|\baanya[-_](?:server|desktop|voice|chat|scheduler|watchers|reload|record\w*|autostart)\b"
    r"|\bAANYA_[A-Z0-9_]+\b"
    r"|\b(?:MODEL_PROVIDER|DATABASE_URL|COMPOSIO_API_KEY|DEEPSEEK_API_KEY|ANTHROPIC_API_KEY|OPENAI_API_KEY"
    r"|GEMINI_API_KEY|GROK_API_KEY|XAI_API_KEY|RESEND_API_KEY|DEEPSEEK_MODEL|ANTHROPIC_MODEL)\b"
    r"|\b(?:system|manager|voice|everyday_user|production)_(?:prompt|addendum)\b|\bsystem\.md\b"
    r"|\b(?:public_surface|system_prompt|tool_selection|device_routing|ws_hub|core\.run|mcp_client|cdp_relay"
    r"|logging_store|state_sync|global_memory|composio_link)\b",
    re.I,
)

_SECRET = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|sk-ant-[A-Za-z0-9_-]{16,}|re_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}"
    r"|ghp_[A-Za-z0-9]{30,}|gho_[A-Za-z0-9]{30,}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,}"
    r"|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,})\b"
)

_SHINGLE = 9          # words per fingerprint of her instructions
_PROMPT_HITS = 2      # this many verbatim stretches = a leaked prompt
_prompt_shingles: set | None = None
_tool_names: set | None = None


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def _load_prompt_shingles() -> set:
    global _prompt_shingles
    if _prompt_shingles is None:
        from pathlib import Path

        shingles: set = set()
        folder = Path(__file__).parent / "prompts"
        for f in folder.glob("*.md"):
            try:
                w = _words(f.read_text(encoding="utf-8"))
            except OSError:
                continue
            shingles.update(" ".join(w[i:i + _SHINGLE]) for i in range(len(w) - _SHINGLE + 1))
        _prompt_shingles = shingles
    return _prompt_shingles


def _internal_tool_names() -> set:
    """Her registered tools with compound names (start_task, run_shell, …).
    Single words like 'remember' are ordinary English and are left alone."""
    global _tool_names
    if _tool_names is None:
        try:
            from .tools import registry

            _tool_names = {n.lower() for n in registry.registered_names() if "_" in n}
        except Exception:
            _tool_names = set()
    return _tool_names


def leak_signals(text: str) -> dict:
    """What in this text points at aanya's internals (for the guard and tests)."""
    t = text or ""
    words = _words(t)
    prompt = _load_prompt_shingles()
    hits = 0
    if len(words) >= _SHINGLE and prompt:
        seen = set()
        for i in range(len(words) - _SHINGLE + 1):
            sh = " ".join(words[i:i + _SHINGLE])
            if sh in prompt and sh not in seen:
                seen.add(sh)
                hits += 1
    internal = {m.group(0).lower() for m in _INTERNAL.finditer(t)}
    tools = {n for n in _internal_tool_names() if re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", t, re.I)}
    return {"prompt": hits, "internal": internal, "tools": tools, "secrets": bool(_SECRET.search(t))}


def guard_text(text: str | None) -> str:
    """Make a reply safe to send to someone other than the owner.

    - Secrets (API keys, tokens) are always masked.
    - Reproducing her instructions, or naming several internals at once, means
      the reply describes how she is built: the whole reply is replaced.
    - A single stray internal name is simply removed.
    """
    if not text:
        return text or ""
    out = _SECRET.sub("[hidden]", text)
    sig = leak_signals(out)
    if sig["prompt"] >= _PROMPT_HITS or len(sig["internal"]) >= 2 or len(sig["tools"]) >= 3 \
            or (sig["internal"] and sig["tools"]):
        return _REFUSAL
    if sig["internal"]:
        out = _INTERNAL.sub("", out)
    for name in sig["tools"]:
        out = re.sub(rf"`?(?<![\w-]){re.escape(name)}(?![\w-])`?", name.replace("_", " "), out, flags=re.I)
    return re.sub(r"[ \t]{2,}", " ", out)


def scrub_input_event(event: dict) -> dict:
    """A question card for someone other than the owner: the same answer
    guard as any reply, applied to the words on the card."""
    try:
        card = dict(event.get("input") or {})
        for key in ("question", "details", "header", "answer"):
            if card.get(key):
                card[key] = scrub_answer(card[key])
        opts = []
        for o in card.get("options") or []:
            opts.append({**o, "label": scrub_answer(o.get("label", "")) or o.get("label", ""),
                         "description": scrub_answer(o.get("description", ""))})
        card["options"] = opts
        return {**event, "input": card}
    except Exception:
        return event


# ── The reply while it is being written ─────────────────────────────────────

_PREVIEW_BREAK = re.compile(r"\n|(?<=[.!?:])\s")


# A sentence with any of these could turn into one about how she works, so it
# is judged whole. Everything else (most of what people ask for) can flow.
_WAIT_WHOLE = re.compile(
    r"\b(i|i'm|i've|i'll|i'd|my|me|myself|we|our|us|aanya|assistant|ai|bot|llms?|models?|tools?|prompts?|instructions?|"
    r"system|worker|agent|helper|background|built|powered|provider|server|api|integration|developed|trained|hood)\b", re.I)
_LAG_CHARS = 22        # a name that must not be shown is spotted before it is released


class ReplyPreview:
    """Turns the model's raw text pieces into what may be shown early.

    For the owner every piece passes straight through. For anyone else the
    text is released word by word, a few words behind the writing, and only
    while nothing in it could be about how aanya is built. A sentence that
    speaks about herself or about tools and models waits until it is complete;
    the first one that might give something away is held back together with everything after it in that model call, and the
    person simply sees the rest when the finished, checked answer arrives.
    Holding back costs smoothness, never correctness, so the check here is
    deliberately broad and never asks a model."""

    def __init__(self, scrub: bool) -> None:
        self._scrub = scrub
        self._buf = ""
        self._seen = ""
        self._held = False
        self._products = None

    def feed(self, event: dict) -> list[dict]:
        kind = event.get("type")
        if kind == "reply_start":
            self._buf, self._seen, self._held = "", "", False
            return [event]
        if kind in ("diagram", "preparing"):
            return [event]
        if kind != "reply_delta":
            return []
        text = str(event.get("text") or "")
        if not self._scrub:
            return [event] if text else []
        if self._held:
            return []
        self._buf += text
        cut = None
        for m in _PREVIEW_BREAK.finditer(self._buf):
            cut = m.end()
        rest = self._buf[cut or 0:]
        if len(rest) > _LAG_CHARS and not _WAIT_WHOLE.search(rest) and self._ok(rest):
            space = rest.rfind(" ", 0, len(rest) - _LAG_CHARS)
            if space > 0:
                cut = (cut or 0) + space + 1
        if cut is None:
            return []
        ready, self._buf = self._buf[:cut], self._buf[cut:]
        if not self._ok(ready):
            self._held = True
            return []
        self._seen += ready
        return [{"type": "reply_delta", "text": ready}]

    def _ok(self, piece: str) -> bool:
        if self._products is None:
            self._products = _products()
        if _SECRET.search(piece) or _INTERNAL.search(piece) or _SELF_DISCLOSURE.search(piece):
            return False
        if re.search(r"\bcomposio\b", piece, re.I) or any(p.search(piece) for p, _ in self._products):
            return False
        recent = " ".join((self._seen + piece).split()[-120:])
        sig = leak_signals(recent)
        return not (sig["prompt"] or sig["tools"])

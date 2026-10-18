"""Write extracted learn-mode knowledge into the stores aanya already reads.

No new retrieval path is needed: core.run already injects
  * site maps for a host named in the request (site_memory.maps_for_query),
  * app notes for an app named in the request (app_memory.maps_for_query),
  * saved workflows whose description matches (workflows.retrieval),
  * relevant memories (memory retrieval).
So "what's my attendance on the portal" lands on the learned page and procedure.
"""
from __future__ import annotations

import json
import re

from ..workflows.rules import _PLACEHOLDER_RE

SOURCE = "learn"


def _fix_params(steps: list[dict], params: list[dict]) -> list[dict]:
    """Declare exactly the {{placeholders}} the steps use (validate_steps is strict)."""
    used = set(_PLACEHOLDER_RE.findall(json.dumps([s.get("arguments", {}) for s in steps])))
    by_name = {p["name"]: p for p in params if p.get("name")}
    return [by_name.get(n, {"name": n, "description": n.replace("_", " ")}) for n in sorted(used)]


def _proc_target_key(proc: dict) -> str | None:
    """A key for grouping procedures demonstrated against the same site/app.
    Same target -> one workflow, not one fragment per micro-step."""
    from .. import site_memory
    where = (proc.get("where") or "").strip().lower()
    if not where:
        return None
    host = site_memory.host_of(where)
    return host if _host_ok(host) else where


def _merge_procedures(procs: list[dict]) -> list[dict]:
    """One taught demonstration can yield several procedures for the SAME
    site/app (e.g. 'claim a task' and 'run it in order' on one board). Saving
    each as its own workflow fragments the teaching and makes retrieval surface
    a different partial one each time. Combine same-target runnable procedures
    into one ordered workflow; leave distinct targets (and no-step notes)
    alone."""
    groups: dict[str, dict] = {}
    out: list[dict] = []
    for proc in procs:
        key = _proc_target_key(proc)
        # Only merge procedures that have runnable steps AND a shared target;
        # everything else passes through untouched.
        if not key or not proc.get("steps"):
            out.append(proc)
            continue
        if key not in groups:
            merged = dict(proc)
            merged["steps"] = list(proc.get("steps") or [])
            merged["steps_text"] = list(proc.get("steps_text") or [])
            merged["params"] = list(proc.get("params") or [])
            groups[key] = merged
            out.append(merged)
        else:
            g = groups[key]
            g["steps"] += proc.get("steps") or []
            g["steps_text"] += proc.get("steps_text") or []
            seen = {p.get("name") for p in g["params"]}
            g["params"] += [p for p in (proc.get("params") or []) if p.get("name") not in seen]
            # keep the longest title/description as the canonical one
            if len(proc.get("title", "")) > len(g.get("title", "")):
                g["title"] = proc["title"]
            if len(proc.get("description", "")) > len(g.get("description", "")):
                g["description"] = proc["description"]
            g["browser"] = g.get("browser") or proc.get("browser")
    return out


def _host_ok(host: str) -> bool:
    return bool(re.match(r"^[a-z0-9.-]+\.[a-z]{2,}(:\d+)?$", (host or "").lower().removeprefix("www.")))


def browser_note(browser: str, host: str) -> str:
    """Where the user's login for a site lives, phrased as an instruction.
    Prefer the fast path (aanya's own Chrome + browser tools) when she can be
    signed in there; fall back to driving the user's own browser by computer
    use only when the login lives only there."""
    return (f"For {host}: fastest is aanya's own Chrome with the browser tools (click by label) "
            f"if she is signed in there — open it and sign in once if needed. The user demonstrated "
            f"this signed in to {browser}; if the login exists only in {browser}, open {host} there "
            f"(open -a \"{browser}\" \"<url>\") and drive it with desktop_control instead. Use a "
            f"screenshot only when the page cannot be driven by label or a step fails.")


def persist(knowledge: dict, *, session_id: int | None = None) -> dict:
    """Returns counts of what was saved (shown in the app and the tool result)."""
    from .. import app_memory, site_memory
    from ..tools import memory_self, workflow_manage

    saved = {"site_landmarks": 0, "app_notes": 0, "workflows": [], "memories": 0, "memory_ids": [],
             "hosts": [], "apps": []}
    topic = knowledge.get("topic") or knowledge.get("title") or ""

    for site in knowledge.get("sites") or []:
        host = site_memory.host_of(site["host"])
        if not host or not _host_ok(host):
            continue
        n = 0
        landmarks = list(site["landmarks"])
        if site.get("browser"):
            landmarks.append({"kind": "gotcha", "note": browser_note(site["browser"], host)})
        for lm in landmarks:
            if site_memory.add(host, lm["note"], kind=lm["kind"], source=SOURCE):
                n += 1
        if n:
            saved["site_landmarks"] += n
            saved["hosts"].append(host)

    for app in knowledge.get("apps") or []:
        n = 0
        for note in app["notes"]:
            if app_memory.add(app["app"], note["note"], kind=note["kind"], source=SOURCE):
                n += 1
        if n:
            saved["app_notes"] += n
            saved["apps"].append(app["app"])

    for proc in _merge_procedures(knowledge.get("procedures") or []):
        title = proc["title"]
        steps_text = proc.get("steps_text") or []
        description = proc.get("description") or title
        where = proc.get("where") or ""
        full_desc = description + (f" ({where})" if where else "")
        if steps_text:
            full_desc += " Taught by demonstration. Steps: " + " ".join(
                f"{i + 1}) {s}" for i, s in enumerate(steps_text))
        if proc.get("browser"):
            full_desc += " " + browser_note(proc["browser"], where or "this site")
        steps = proc.get("steps") or []
        if steps:
            params = _fix_params(steps, proc.get("params") or [])
            result = workflow_manage._save_workflow(title, full_desc[:2000], "guided", steps, params)
            if result.startswith("Saved workflow"):
                m = re.search(r"#(\d+)", result)
                saved["workflows"].append({"id": int(m.group(1)) if m else None, "title": title})
                continue
            if result.startswith("Already have"):
                saved["workflows"].append({"id": None, "title": title, "note": "matched an existing workflow"})
                continue
        # No runnable steps (a desktop app, or steps the model could not express):
        # keep the procedure as an app/site note so it still comes back in context.
        note = f"How to {title.lower().removeprefix('how to ')}: " + "; ".join(steps_text or [description])
        if where and _host_ok(site_memory.host_of(where)):
            if site_memory.add(site_memory.host_of(where), note[:600], kind="action", source=SOURCE):
                saved["site_landmarks"] += 1
        elif where and app_memory.add(where, note[:600], kind="approach", source=SOURCE):
            saved["app_notes"] += 1

    entities = [e for e in [topic, *saved["hosts"], *saved["apps"]] if e]
    facts = list(knowledge.get("facts") or [])
    substantive = any(knowledge.get(k) for k in ("sites", "apps", "procedures", "facts"))
    if knowledge.get("summary") and substantive:
        tag = f" (learn session #{session_id})" if session_id else ""
        facts.append(f"Learned by demonstration{tag}: {knowledge.get('title', '')}. {knowledge['summary']}")
    for fact in facts[:12]:
        res = memory_self._remember(fact, type="reference", entities=entities[:4])
        if res.startswith("Saved"):
            saved["memories"] += 1
            m = re.search(r"#(\d+)", res)
            if m:
                saved["memory_ids"].append(int(m.group(1)))
    return saved


def unlearn(knowledge: dict | None) -> int:
    """Remove what a previous run of a session taught: its landmarks, app
    notes, workflows and memories. Used by forget and before a re-learn, so a
    corrected run replaces the old one instead of piling on top of it."""
    from .. import app_memory, site_memory
    from ..memory import store as mem_store
    from ..workflows import store as wf_store

    k = knowledge or {}
    removed = 0
    for site in k.get("sites") or []:
        for lm in site.get("landmarks") or []:
            removed += site_memory.forget(site.get("host", ""), lm.get("note"))
        if site.get("browser"):
            removed += site_memory.forget(site_memory.host_of(site.get("host", "")),
                                          browser_note(site["browser"], site_memory.host_of(site.get("host", ""))))
    for app in k.get("apps") or []:
        for n in app.get("notes") or []:
            removed += app_memory.forget(app.get("app", ""), n.get("note"))
    saved = k.get("saved") or {}
    for wf in saved.get("workflows") or []:
        if wf.get("id") and wf_store.delete(int(wf["id"])):
            removed += 1
    for mid in saved.get("memory_ids") or []:
        if mem_store.delete_memory(int(mid)):
            removed += 1
    return removed

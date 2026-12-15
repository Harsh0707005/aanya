"""lookup: read web data in one call, using what was worked out before.

See orchestrator/lookups.py. The first time a kind of data is read off a site
costs exploring; save what worked, and every later question is one call.
"""

from __future__ import annotations

from .. import lookups
from .base import Tool
from .registry import register


def _handler(action: str = "list", name: str = "", params: dict | None = None, calls: list | None = None,
             fresh: bool = False, url: str = "", recipe: dict | None = None, **_) -> str:
    action = (action or "list").lower()
    if action == "run":
        r = lookups.get(name)
        if r is None:
            return f"error: no saved lookup named {name!r}. lookup(action='list') shows what exists."
        res = lookups.run(r, params or {}, fresh=fresh)
        lookups._record(r["name"], res.get("ok", False))
        if not res.get("ok"):
            return ("error: " + res.get("error", "failed") + (
                " If the site changed, work out the new request, then save it again with the same name." if r["fail_count"] >= 1 else ""))
        return lookups.render({"source": r["name"], **res})
    if action == "run_many":
        if not calls:
            return "error: give calls=[{name, params}, ...]"
        return lookups.render({"results": lookups.run_many(calls[:12], fresh=fresh)})
    if action == "save":
        problem = lookups.save(recipe or {})
        return f"error: {problem}" if problem else f"saved lookup {recipe['name']!r}. Next time: lookup(action='run', name='{recipe['name']}', params={{...}})."
    if action == "list":
        items = lookups.list_all()
        if not items:
            return "no saved lookups yet."
        return "\n".join(f"- {r['name']}({', '.join(r['params'])}): {r['description']} [used {r['use_count']}x{', failing' if r['fail_count'] else ''}]" for r in items)
    if action == "forget":
        return "forgotten." if lookups.forget(name) else "error: nothing with that name."
    if action == "probe":
        return lookups.probe(url) if url else "error: give url"
    return "error: action must be run, run_many, save, list, forget or probe"


register(Tool(
    name="lookup",
    description=(
        "Read data off the web in ONE fast call, using a recipe saved earlier, instead of fetching and parsing a "
        "page by hand every time. run(name, params) fetches and returns just the wanted values (answers are cached "
        "for a couple of minutes); run_many(calls=[{name, params},...]) runs several AT ONCE, so use it whenever a "
        "request needs more than one lookup. When you have to work out how to read something yourself, save it "
        "afterwards: save(recipe={name, description, params, request, extract, cache_seconds}) so the next question "
        "is a single call. probe(url) shows where a page's data really comes from (embedded JSON, the endpoints its "
        "scripts call): look for that data source first, it is faster and steadier than reading the page's HTML. "
        "A recipe: request={method, url with {placeholders}, headers?, body?}; extract={format:'json', list:'a.b[*]', "
        "fields:{out:'path.in.item'}} or {format:'embedded', marker:'regex just before a script\'s data', list, fields} (data a page ships inside its own script, e.g. __NEXT_DATA__ or AF_initDataCallback); or {format:'regex', regex:[{name, pattern, names:[...]}]} where names turns each match into an aligned row (price with ITS airline), e.g. over aria-labels; or {format:'text'}; "
        "params={placeholder:{description, required?, default?}}. Never put keys, tokens or cookies in a recipe."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["run", "run_many", "save", "list", "forget", "probe"]},
            "name": {"type": "string", "description": "the lookup's name (run, forget)"},
            "params": {"type": "object", "description": "values for the lookup's placeholders (run)"},
            "calls": {"type": "array", "items": {"type": "object"}, "description": "run_many: [{name, params}, ...]"},
            "fresh": {"type": "boolean", "description": "skip the short-lived cache. Leave it off normally; set it only when the person needs this very second's value"},
            "url": {"type": "string", "description": "probe: the page to inspect"},
            "recipe": {"type": "object", "description": "save: the recipe"},
        },
        "required": ["action"],
    },
    handler=_handler,
    parallel_safe=True,
))

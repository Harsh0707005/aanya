"""site_note — aanya's tool for building and using her map of a website.

The moment she learns where something is on a site (a URL that opens a page,
how to reach a thing, a reliable way to read its content, a gotcha), she saves
it here keyed by the site's host. Next time she works that site, the whole map
is surfaced to her automatically (before she navigates, and again the moment
she lands), so she goes straight to what she needs instead of re-crawling.

Generic over any site — nothing here is tied to a specific one.
"""

from __future__ import annotations

from .. import site_memory
from .base import Tool
from .registry import register

_VALID = ("save", "recall", "forget", "list_sites")


def _site_note(
    action: str,
    site: str = "",
    note: str = "",
    kind: str = "note",
) -> str:
    act = (action or "").strip().lower()
    if act not in _VALID:
        return f"error: unknown action {action!r}. Valid: {', '.join(_VALID)}."

    if act == "list_sites":
        hosts = site_memory.known_hosts()
        if not hosts:
            return "You have no site maps yet."
        return "Sites you have a map for:\n" + "\n".join(f"- {h}" for h in sorted(hosts))

    host = site_memory.host_of(site)
    if not host:
        return "error: 'site' (a URL or host like www.linkedin.com) is required."

    if act == "recall":
        m = site_memory.render_map(host)
        return m or f"No map yet for {host} — nothing learned about it."

    if act == "forget":
        n = (note or "").strip() or None
        removed = site_memory.forget(host, n)
        if n is None:
            return f"Cleared the whole map for {host} ({removed} landmark(s) removed)."
        return (
            f"Removed {removed} landmark(s) matching that note on {host}."
            if removed else f"No landmark matching that note on {host}."
        )

    # save
    n = (note or "").strip()
    if not n:
        return "error: 'note' (the thing to remember about the site) is required to save."
    ok = site_memory.add(host, n, kind=(kind or "note"))
    if not ok:
        return "error: could not save the site note (store unavailable)."
    return f"Saved to your map of {host}: [{(kind or 'note').strip().lower()}] {n}"


register(
    Tool(
        name="site_note",
        description=(
            "Your durable map of a website. Save WHERE things are on a site so next "
            "time you go straight there instead of re-crawling. Call it the moment you "
            "learn something reusable about a site: a URL that opens a page (e.g. the "
            "messaging inbox is /messaging/), how to reach or read a thing, a DOM "
            "selector that reliably works, or a gotcha. Keyed by the site's host, so it "
            "applies to every future visit. Actions: save (site + note, optional kind: "
            "page/path/selector/action/gotcha/note); recall (site — get the map you've "
            "built); forget (site, optional note — drop one landmark or the whole map); "
            "list_sites (which sites you have a map for). When you navigate to a site "
            "you've used before, its map is shown to you automatically — this tool is "
            "for adding to it and for looking one up on demand."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_VALID),
                    "description": "save | recall | forget | list_sites",
                },
                "site": {
                    "type": "string",
                    "description": "The site's URL or host (e.g. https://www.linkedin.com/messaging/ or www.linkedin.com). Required for save/recall/forget.",
                },
                "note": {
                    "type": "string",
                    "description": "For save: the thing to remember (one concrete, reusable fact). For forget: the exact note to drop (omit to clear the whole site).",
                },
                "kind": {
                    "type": "string",
                    "enum": list(site_memory.KINDS),
                    "description": "Optional category of the note when saving: page (a URL/landmark), path (how to reach something), selector (a DOM selector), action (how to do a thing), gotcha, or note.",
                },
            },
            "required": ["action"],
        },
        handler=_site_note,
        # Read-modify-write on shared per-host state — keep it off the parallel
        # path so two concurrent saves can't race the support-count upsert.
        parallel_safe=False,
    )
)

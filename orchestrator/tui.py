"""`aanya-tui` — interactive terminal chat UI for Aanya.

Browse past conversations (including Voice · day groups from unscoped voice/
REPL history), open one, scroll the thread, type new messages, or start a new
chat. Every reply goes through the exact same `core.run()` path as voice mode
— same provider, memory, tools, and prompts. The only differences: you type,
and answers render as text instead of TTS.
"""

from __future__ import annotations

import sys
from datetime import datetime

from dotenv import load_dotenv
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Footer, Input, Label, ListItem, ListView, Static

from . import conversations as conv
from . import markdown_lite
from . import remote_client
from .core import run as core_run
from .markdown_lite import BOLD, CODE, ITALIC


def _escape_markup(text: str) -> str:
    """Escape Textual/Rich markup metacharacters in plain content."""
    return (text or "").replace("[", r"\[")


# Sidebar title column is narrow (Claude Code / Groq style); truncate so
# long conversation names don't wrap into an unreadable multi-line blob.
_SIDEBAR_TITLE_MAX = 22


def _render_assistant(text: str) -> str:
    """Render an assistant reply via markdown_lite → Textual markup.

    Keeps styling restrained (bold/italic/dim only — no accent colors) so the
    chat pane stays close to a plain terminal aesthetic.
    """
    parts: list[str] = []
    for block in markdown_lite.parse(text or ""):
        body_bits: list[str] = []
        for run in block.runs:
            chunk = _escape_markup(run.text)
            styles = run.styles or frozenset()
            if CODE in styles:
                chunk = f"[dim]{chunk}[/dim]"
            if BOLD in styles:
                chunk = f"[bold]{chunk}[/bold]"
            if ITALIC in styles:
                chunk = f"[italic]{chunk}[/italic]"
            body_bits.append(chunk)
        body = "".join(body_bits)
        if block.kind == "bullet":
            parts.append(f"  • {body}")
        elif block.kind == "number":
            parts.append(f"  {_escape_markup(block.marker)} {body}")
        elif block.kind == "heading":
            parts.append(f"[bold]{body}[/bold]")
        elif block.kind == "code":
            parts.append(f"[dim]{body}[/dim]")
        else:
            parts.append(body)
    return "\n".join(parts) if parts else _escape_markup(text or "")


def _format_stamp(stamp) -> str:
    if stamp is None:
        return ""
    if isinstance(stamp, datetime):
        local = stamp.astimezone() if stamp.tzinfo else stamp
        return local.strftime("%b %d %H:%M")
    return str(stamp)


def _truncate_title(title: str, max_len: int = _SIDEBAR_TITLE_MAX) -> str:
    text = title or "(untitled)"
    if len(text) <= max_len:
        return text
    if max_len <= 1:
        return "…"
    return text[: max_len - 1] + "…"


def _is_task_source(source: str | None) -> bool:
    """True for background-worker exchanges (`task:<id>:<title>`)."""
    return bool(source) and str(source).startswith("task:")


def _task_title_from_source(source: str) -> str:
    """Title after `task:<id>:` — same split as ui/history (keeps colons in titles)."""
    parts = str(source).split(":", 2)
    if len(parts) >= 3 and parts[2].strip():
        return parts[2].strip()
    return "background task"


class ConversationItem(ListItem):
    """One sidebar row — either a real conversation or a Voice · day group."""

    def __init__(self, row: dict) -> None:
        self.row = row
        kind = row.get("kind") or "conversation"
        count = int(row.get("message_count") or 0)
        stamp = _format_stamp(row.get("updated_at"))
        meta = f"{count} msg" if count == 1 else f"{count} msgs"
        if stamp:
            meta = f"{meta} · {stamp}"
        title = _truncate_title(row.get("title") or "(untitled)")
        style = "dim" if kind == "day" else "bold"
        label = Label(f"[{style}]{_escape_markup(title)}[/{style}]\n[dim]{meta}[/dim]")
        super().__init__(label)


class AanyaTUI(App):
    """Scrollable conversation list + chat pane + input."""

    TITLE = "aanya"
    CSS = """
    Screen {
        layout: vertical;
        background: $background;
        color: $text;
    }
    #body {
        height: 1fr;
    }
    /* Narrow sidebar — chat pane takes the rest (Claude Code / Groq style). */
    #sidebar {
        width: 24;
        min-width: 20;
        max-width: 28;
        border-right: solid $foreground 20%;
        background: $background;
    }
    #sidebar-title {
        padding: 0 1;
        color: $text-muted;
    }
    #conv-list {
        height: 1fr;
    }
    #main {
        width: 1fr;
        background: $background;
    }
    #thread-title {
        padding: 0 1;
        color: $text-muted;
        border-bottom: solid $foreground 15%;
    }
    #thread {
        height: 1fr;
        padding: 0 1;
    }
    /* User messages: muted gray block, clearly visible on pure black.
       xterm-238–241 range (#444–#626) — not $boost, which reads as nearly
       black on a dark terminal and makes user turns hard to spot. */
    .turn-you {
        background: #4e4e4e;
        color: $text;
        padding: 0 1;
        margin: 1 0;
    }
    /* Assistant messages: plain text, no background / label / separator. */
    .turn-aanya {
        color: $text;
        padding: 0 1;
        margin: 1 0;
    }
    /* Background-task worker exchanges: NOT a user bubble, NOT a plain reply.
       Indented + thin left accent so task dispatch/result never looks like
       something the user said (or a normal aanya turn). */
    .turn-task {
        margin: 1 0 1 3;
        padding: 0 1 0 1;
        border-left: tall $foreground 40%;
        background: transparent;
        color: $text-muted;
    }
    .turn-task-header {
        color: $text-muted;
        padding: 0;
        margin: 0;
    }
    .turn-task-detail {
        color: $text-muted;
        padding: 0 0 0 1;
        margin: 0;
    }
    #status {
        height: 1;
        padding: 0 1;
        color: $text-muted;
    }
    /* Lives inside #main (same column as the message pane), in normal
       vertical flow ABOVE the docked Footer. Do NOT dock:bottom — that
       stacks on Footer's edge and covers the typing line.
       Height must leave room for Input's default tall border (3 rows):
       1 for our border-top + 3 for the Input = 4. A shorter row crushes
       the Input's content_region to height 0 so typed text is invisible. */
    #input-row {
        height: 4;
        min-height: 4;
        border-top: solid $foreground 15%;
        background: $background;
        /* Match #thread's horizontal padding so the box lines up with messages. */
        padding: 0 1;
    }
    #prompt {
        width: 100%;
        height: 3;
        border: tall $foreground 30%;
        background: $background;
    }
    #prompt:focus {
        border: tall $foreground 55%;
    }
    ListItem {
        padding: 0 1;
        margin: 0;
    }
    ListItem.--highlight {
        background: $boost;
    }
    Footer {
        background: $background;
        color: $text-muted;
    }
    """
    BINDINGS = [
        Binding("n", "new_conversation", "New", show=True),
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("l", "open_selected", "Open", show=False),
        Binding("right", "open_selected", "Open", show=False),
        # Enter is owned by the Input (send) and by ListView.Selected (open) —
        # do NOT bind it at the app level or it steals submit from the prompt.
        Binding("ctrl+c", "quit", "Quit", show=True, priority=True),
        Binding("q", "quit", "Quit", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[dict] = []
        self._current: dict | None = None
        self._busy = False
        self._conversation_id: str | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="body"):
            with Vertical(id="sidebar"):
                yield Label("conversations  (n = new)", id="sidebar-title")
                yield ListView(id="conv-list")
            with Vertical(id="main"):
                yield Label("no conversation open — press n or open one", id="thread-title")
                yield VerticalScroll(id="thread")
                yield Label("", id="status")
                # Input sits in the chat column (not full terminal width) and
                # stays above the docked Footer so typed characters stay visible.
                with Horizontal(id="input-row"):
                    yield Input(
                        placeholder="type a message…  (Enter to send)",
                        id="prompt",
                    )
        yield Footer()

    def on_mount(self) -> None:
        self.refresh_sidebar()
        self.query_one("#prompt", Input).focus()

    # --- sidebar / thread ------------------------------------------------

    def refresh_sidebar(self, select_id: str | None = None) -> None:
        self._rows = conv.list_conversations()
        listing = self.query_one("#conv-list", ListView)
        listing.clear()
        select_index = 0
        for i, row in enumerate(self._rows):
            listing.append(ConversationItem(row))
            if select_id and row.get("id") == select_id:
                select_index = i
        if self._rows:
            listing.index = select_index

    def _set_status(self, text: str) -> None:
        self.query_one("#status", Label).update(text)

    def _set_thread_title(self, title: str) -> None:
        self.query_one("#thread-title", Label).update(_escape_markup(title))

    def _clear_thread(self) -> None:
        thread = self.query_one("#thread", VerticalScroll)
        thread.remove_children()

    def _append_exchange(
        self, query: str, response: str, source: str | None = None
    ) -> None:
        thread = self.query_one("#thread", VerticalScroll)
        if _is_task_source(source):
            title = _task_title_from_source(source or "")
            header = f"[dim]⚙ background task — {_escape_markup(title)}[/dim]"
            instruction = f"[dim]{_escape_markup(query)}[/dim]"
            # Keep result selectable/readable but muted — not turn-you / turn-aanya.
            result = f"[dim]{_escape_markup(response)}[/dim]"
            thread.mount(
                Vertical(
                    Static(header, classes="turn-task-header"),
                    Static(instruction, classes="turn-task-detail"),
                    Static(result, classes="turn-task-detail"),
                    classes="turn-task",
                )
            )
        else:
            thread.mount(Static(_escape_markup(query), classes="turn-you"))
            thread.mount(Static(_render_assistant(response), classes="turn-aanya"))
        thread.scroll_end(animate=False)

    def _load_exchanges(self, exchanges: list[dict]) -> None:
        self._clear_thread()
        if not exchanges:
            thread = self.query_one("#thread", VerticalScroll)
            thread.mount(Static("[dim](empty — say something)[/dim]", id="empty-hint"))
            return
        for ex in exchanges:
            self._append_exchange(
                ex.get("query") or "",
                ex.get("response") or "",
                ex.get("source"),
            )

    def open_row(self, row: dict) -> None:
        self._current = row
        kind = row.get("kind") or "conversation"
        self._set_thread_title(row.get("title") or "(untitled)")
        if kind == "day":
            self._conversation_id = None
            exchanges = conv.day_exchanges(row["day_start"], row["day_end"])
        else:
            self._conversation_id = row.get("id")
            exchanges = conv.conversation_exchanges(self._conversation_id) if self._conversation_id else []
        self._load_exchanges(exchanges)
        self._set_status("")
        self.query_one("#prompt", Input).focus()

    # --- actions ---------------------------------------------------------

    def action_cursor_down(self) -> None:
        if isinstance(self.focused, Input):
            return
        self.query_one("#conv-list", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        if isinstance(self.focused, Input):
            return
        self.query_one("#conv-list", ListView).action_cursor_up()

    def action_open_selected(self) -> None:
        if isinstance(self.focused, Input):
            return
        listing = self.query_one("#conv-list", ListView)
        if listing.index is None or not self._rows:
            return
        idx = listing.index
        if 0 <= idx < len(self._rows):
            self.open_row(self._rows[idx])

    def action_new_conversation(self) -> None:
        if self._busy:
            return
        # Don't steal the letter "n" while the user is typing a message.
        if isinstance(self.focused, Input):
            return
        cid = conv.create_conversation(conv._PLACEHOLDER_TITLE, source="tui")
        if cid is None:
            # DB down — still let the user chat; exchanges just won't persist
            # under a durable id. Keep an ephemeral local id so the pane works.
            cid = f"local:{datetime.now().timestamp()}"
            row = {
                "id": cid,
                "kind": "conversation",
                "title": conv._PLACEHOLDER_TITLE,
                "updated_at": datetime.now().astimezone(),
                "message_count": 0,
                "day_start": None,
                "day_end": None,
                "source": "tui",
            }
            self._rows = [row] + self._rows
            listing = self.query_one("#conv-list", ListView)
            listing.clear()
            for r in self._rows:
                listing.append(ConversationItem(r))
            listing.index = 0
            self.open_row(row)
            self._set_status("database unavailable — chat works, history won't persist")
            return
        self.refresh_sidebar(select_id=cid)
        row = next((r for r in self._rows if r.get("id") == cid), None)
        if row:
            self.open_row(row)

    @on(ListView.Selected, "#conv-list")
    def _on_list_selected(self, event: ListView.Selected) -> None:
        item = event.item
        if isinstance(item, ConversationItem):
            self.open_row(item.row)

    @on(Input.Submitted, "#prompt")
    def _on_submit(self, event: Input.Submitted) -> None:
        text = (event.value or "").strip()
        if not text or self._busy:
            return
        event.input.value = ""
        self._send(text)

    def _ensure_conversation_for_send(self, first_message: str) -> str | None:
        """Return a conversation_id ready for core.run, upgrading a day group
        or creating a new thread if needed."""
        if self._current is None:
            # No selection — start a new conversation from this message.
            title = conv.title_from_query(first_message)
            cid = conv.create_conversation(title, source="tui")
            if cid is None:
                return None
            self.refresh_sidebar(select_id=cid)
            row = next((r for r in self._rows if r.get("id") == cid), None)
            if row:
                self.open_row(row)
            else:
                self._conversation_id = cid
                self._current = {
                    "id": cid,
                    "kind": "conversation",
                    "title": title,
                }
            return cid

        kind = self._current.get("kind") or "conversation"
        if kind == "day":
            title = conv.title_from_query(first_message)
            cid = conv.upgrade_day_to_conversation(
                self._current["day_start"],
                self._current["day_end"],
                title=title,
                source="tui",
            )
            if cid is None:
                self._set_status("couldn't upgrade voice day — is the database up?")
                return None
            self.refresh_sidebar(select_id=cid)
            row = next((r for r in self._rows if r.get("id") == cid), None)
            if row:
                # Keep the existing history visible; just switch identity.
                self._current = row
                self._conversation_id = cid
                self._set_thread_title(row.get("title") or title)
            else:
                self._conversation_id = cid
            return cid

        cid = self._conversation_id or self._current.get("id")
        if cid and not str(cid).startswith("local:"):
            # First message into a placeholder-titled thread → name it.
            if (self._current.get("title") == conv._PLACEHOLDER_TITLE) or not self._current.get(
                "message_count"
            ):
                title = conv.title_from_query(first_message)
                conv.set_conversation_title(cid, title, source="seed")
                self._current["title"] = title
                self._set_thread_title(title)
        return cid if cid and not str(cid).startswith("local:") else None

    def _send(self, text: str) -> None:
        cid = self._ensure_conversation_for_send(text)
        # Show the user's message immediately for snappy UX.
        thread = self.query_one("#thread", VerticalScroll)
        try:
            self.query_one("#empty-hint", Static).remove()
        except Exception:
            pass
        thread.mount(Static(_escape_markup(text), classes="turn-you"))
        thread.mount(
            Static("[dim]thinking…[/dim]", classes="turn-aanya", id="thinking")
        )
        thread.scroll_end(animate=False)

        self._busy = True
        self._set_status("thinking…")
        self.query_one("#prompt", Input).disabled = True
        self._run_agent(text, cid)

    @work(thread=True, exclusive=True)
    def _run_agent(self, query: str, conversation_id: str | None) -> None:
        status_bits: list[str] = []

        def on_tool_start(name: str) -> None:
            status_bits.append(name)
            self.call_from_thread(self._set_status, f"using tool: {name}")

        def on_tool_result(name: str, result: str) -> None:
            failed = (result or "").startswith(("error:", "refused:"))
            label = f"tool {name} {'failed' if failed else 'done'}"
            self.call_from_thread(self._set_status, label)

        try:
            if remote_client.is_server_mode():
                # Thin-client mode: brain runs remotely; live activity arrives
                # via /ask/stream and is surfaced in the status bar.
                def on_activity(line: str) -> None:
                    # Strip the leading arrow/bar chrome for the compact status.
                    short = line.strip()
                    if len(short) > 80:
                        short = short[:77] + "…"
                    self.call_from_thread(self._set_status, short)

                answer = remote_client.ask(query, on_activity=on_activity)
            else:
                answer = core_run(
                    query,
                    conversation_id=conversation_id,
                    source="tui",
                    manager=True,
                    on_tool_start=on_tool_start,
                    on_tool_result=on_tool_result,
                )
            error = None
        except Exception as exc:
            answer = f"(error: {exc})"
            error = str(exc)

        self.call_from_thread(self._on_agent_done, query, answer, conversation_id, error)

    def _on_agent_done(
        self,
        query: str,
        answer: str,
        conversation_id: str | None,
        error: str | None,
    ) -> None:
        thread = self.query_one("#thread", VerticalScroll)
        try:
            thinking = self.query_one("#thinking", Static)
            thinking.remove()
        except Exception:
            pass
        thread.mount(Static(_render_assistant(answer), classes="turn-aanya"))
        thread.scroll_end(animate=False)

        self._busy = False
        prompt = self.query_one("#prompt", Input)
        prompt.disabled = False
        prompt.focus()
        if error:
            self._set_status(f"error: {error}")
        else:
            self._set_status("")

        select_id = conversation_id
        self.refresh_sidebar(select_id=select_id)
        if select_id:
            row = next((r for r in self._rows if r.get("id") == select_id), None)
            if row:
                self._current = row
                self._conversation_id = select_id
                self._set_thread_title(row.get("title") or "")


def main() -> None:
    load_dotenv()
    # Fire due scheduled tasks while the TUI is up (same as aanya-chat / voice).
    try:
        from .schedules import runner as sched_runner
        from .tasks import runner as task_runner

        def _announce(kind, task, detail: str = "") -> None:
            # Background-task banners stay on stderr so they don't fight the TUI.
            from . import ui

            if kind == "tool_failed":
                return
            ui.print_task_event(kind, task, stream=sys.stderr)

        task_runner.set_event_sink(_announce)
        sched_runner.start_background()
    except Exception as exc:
        print(f"[aanya-tui] warning: background task wiring failed: {exc}", file=sys.stderr)

    AanyaTUI().run()


if __name__ == "__main__":
    main()

"""The waiting line says what is happening in a person's words, and never how."""
import pytest

from orchestrator.now_line import plain


@pytest.mark.parametrize("line, said", [
    ("→ using tool: web_search(query=best monsoon treks near Surat, max_results=5)", "Searching for “best monsoon treks near Surat”"),
    ("  ┃ t2 Trek ideas → using tool: web_search(url=https://www.indiahikes.com/trek/kedarkantha?x=1)", "Reading indiahikes.com"),
    ("→ using tool: workspace_shell(command=curl -s 'https://www.flipkart.com/p/abc' | head)", "Reading flipkart.com"),
    ("→ using tool: workspace_shell(command=python3 /home/aanya/.aanya/x.py)", "Working through the details"),
    ("→ using tool: everyday(action=flight_status, symbol=AI 128)", "Finding the flight"),
    ("→ thinking (DeepSeekProvider)...", "Thinking it through"),
    ("→ note: Nothing under ₹5,000 on the 18th, checking the 19th.", "Nothing under ₹5,000 on the 18th, checking the 19th."),
    ("→ using tool: get_tool_schema(names=['x'])", ""),
    ("→ tool web_search done", ""),
    ("→ using tool: brand_new_thing(a=1)", "Working on it"),
    ("→ using tool: web_api_call(url=http://127.0.0.1:8010/x)", "Working on it"),
])
def test_lines(line, said):
    assert plain(line) == said


def test_no_machinery_leaks():
    for line in ("→ using tool: cursor_agent(prompt=edit /opt/aanya/x.py)", "    ↳ claude-code: editing /home/a/b.py", "→ using tool: composio_multi_execute_tool(tools=[{'tool_slug': 'GMAIL_FETCH_EMAILS'}])"):
        assert not any(w in plain(line).lower() for w in ("cursor", "claude", "composio", "/", "tool"))

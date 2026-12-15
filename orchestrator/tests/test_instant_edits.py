"""A one-file edit handed to a worker is pointed at edit_file first, once."""
import pytest

from orchestrator.tools import start_task as st
from orchestrator.tools import workspace_shell


@pytest.fixture(autouse=True)
def clean():
    st._bounced.clear()
    yield
    st._bounced.clear()


def test_plain_edits_are_bounced_once():
    for title in ("Remove background from wed.png", "Crop the pink portrait square for DP", "Put cutout on light pink background", "Enlarge Surat Vibes text, move to bottom of clip",
                  "Merge the two PDFs", "Compress the video under 10 MB"):
        assert "edit_file" in st._instant_edit(title, title), title
        assert st._instant_edit(title, title) is None, "the second ask must go through"


def test_real_work_is_never_bounced():
    for title in ("Build one-page website for Sugar Loaf", "Create a Diwali reel from 12 photos", "Email the signed PDF to the landlord", "Research best phones under 80000",
                  "Find the offer letter PDF on the Mac", "Fix the login page bug", "Remove the Carnival button from the gallery website", "Compress all the photos in the folder"):
        assert st._instant_edit(title, title) is None, title


def test_the_old_cutout_script_is_redirected():
    assert "remove_background" in workspace_shell._workspace_shell("python3 -c 'from rembg import remove'")


def test_has_it_landed_is_looked_up_on_the_spot():
    assert "flight_status" in st._instant_flight("AI 128 Mumbai landing check")
    assert st._instant_flight("AI 128 Mumbai landing check") is None
    assert st._instant_flight("Find cheap flights to Goa") is None
    assert st._instant_flight("Book AI 128 for March") is None

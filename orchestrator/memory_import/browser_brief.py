"""The brief for the background task that fetches an export in aanya's browser.

Both services work the same way: you ask for an export in settings, and a
download link arrives by email some minutes later. So the task has two halves,
and the second can only happen when aanya can read that email."""

_WHERE = {
    "chatgpt": ("ChatGPT", "https://chatgpt.com",
                "Settings, then Data controls, then Export data, then confirm"),
    "claude": ("Claude", "https://claude.ai",
               "Settings, then Privacy, then Export data"),
}


def brief(source: str, import_id: int) -> str:
    name, url, path = _WHERE[source]
    return (
        f"The person asked you to bring their memory over from {name}. Get their {name} data export and hand it "
        f"to the import_memory tool. Use your own browser (the browser tools).\n\n"
        f"1. Open {url}. If it is not signed in, stop and tell the person to open aanya's browser, sign in to "
        f"{name} there, and ask again. Never ask for or type their password.\n"
        f"2. Request the export: {path}. The menus may have moved; take a snapshot and find the export option. "
        f"Requesting an export is safe and changes nothing in their account.\n"
        f"3. {name} emails a download link, usually within a few minutes, sometimes longer. If the person's email "
        f"is connected, wait for that email (wait_for, up to 30 minutes), open the link in your browser while "
        f"signed in to {name}, and download the zip.\n"
        f"4. Call import_memory(source='{source}', import_id={import_id}, path=<the downloaded zip>). If the file "
        f"is on the person's computer, bring it over with fetch_from_device first.\n\n"
        f"If you cannot get the email or the download, do not keep trying: call "
        f"import_memory(source='{source}', import_id={import_id}, action='give_up') and tell the person the export "
        f"was requested, that {name} will email them a link, and that they can upload that zip in Memory. "
        f"Do not read their conversations yourself and do not copy them by hand."
    )

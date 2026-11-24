"""The brief for the background task that fetches an export in aanya's browser.

Both services work the same way: you ask for an export in settings, and a
download link arrives by email some minutes later. Several steps can need the
person (signing in, a verification code, an inbox aanya cannot read). The
brief's main job is to make the task STOP and say so the moment that happens,
through import_memory(action='need_user'), which shows the person a message
with buttons in Memory and ends the task. See process.start_fetch for the
backstops when the task does not."""

_WHERE = {
    "chatgpt": ("ChatGPT", "https://chatgpt.com",
                "Settings, then Data controls, then Export data, then confirm"),
    "claude": ("Claude", "https://claude.ai",
               "Settings, then Privacy, then Export data"),
}


def brief(source: str, import_id: int) -> str:
    name, url, path = _WHERE[source]
    need = f"import_memory(source='{source}', import_id={import_id}, action='need_user', message=<one plain sentence>)"
    return (
        f"The person asked you to bring their memory over from {name}. Get their {name} data export in your "
        f"own browser (the browser tools) and hand it to the import_memory tool. This is a short, fixed job: "
        f"four steps, no improvising.\n\n"
        f"THE RULE THAT MATTERS MOST: the moment a step needs the person, stop. Call {need} and end your run. "
        f"That shows them your message in Memory with a Try again button, so nothing is lost. Things that need "
        f"the person: {name} is not signed in; a sign-in, password, verification code or captcha is asked for; "
        f"a page asks to confirm it is them; you cannot find the export option after two looks; you cannot read "
        f"the email with the link; the download does not start. Write the message for a person, saying exactly "
        f"what to do, for example: 'Sign in to {name} in my browser, then press Try again.' or '{name} is asking "
        f"for a code it sent to your email. Enter it in my browser, then press Try again.'\n\n"
        f"1. Open {url}. Not signed in means stop (above). Never ask for or type a password or a code.\n"
        f"2. Request the export: {path}. Take a snapshot to find it if the menus moved. Requesting an export "
        f"is safe and changes nothing in their account.\n"
        f"3. {name} emails a download link, usually within a few minutes. Only if the person's email is "
        f"connected as an app can you look for it: check up to three times, a few minutes apart (wait_for). "
        f"If email is not connected, or the email has not come after that, stop with: 'I've asked {name} for "
        f"your export. They email a download link, usually within a few minutes: download the zip from that "
        f"email and drop it here.'\n"
        f"4. With the link: open it in your browser while signed in to {name}, download the zip, and call "
        f"import_memory(source='{source}', import_id={import_id}, path=<the downloaded zip>). If the file is on "
        f"the person's computer, bring it over with fetch_from_device first.\n\n"
        f"Never do any of these: read or copy their conversations page by page; look for an export file "
        f"elsewhere on their computer; open their mailbox in the browser; try a different website or tool; "
        f"retry a step more than twice. If anything is unclear, stopping with a clear message is the right outcome."
    )

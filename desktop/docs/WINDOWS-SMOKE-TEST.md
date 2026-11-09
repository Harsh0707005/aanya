# Windows smoke test — the desktop app's "hands and eyes"

Everything in `desktop/win-helper` (the compiled UIA3 helper) and `desktop/lib/win`
(the PowerShell fallback) was built and unit-tested from a Mac, and the C# was
compile-checked and then built + packaged by the Windows release runner — but
**none of it has executed on a real Windows machine yet.** This checklist is the
5–10 minutes that closes that gap. Do it on a normal Windows 10/11 PC (not a
Copilot+ requirement; nothing here needs an NPU).

Record what you see for anything marked ✎ — the exact text matters more than
pass/fail, because the brain's prompt is tuned to the helper's wording.

---

## 0. Install

1. Download the installer from `latest-win.json` →
   `https://aanya-releases-014490262341.s3.ap-south-1.amazonaws.com/desktop/latest-win.json`
   (`exe_url`). Expect SmartScreen's "Windows protected your PC" (unsigned
   build) → **More info → Run anyway**. ✎ note the exact publisher line shown.
2. Install, launch, sign in with a normal (non-owner) account.
3. Confirm the device link is up: Settings should show the device connected,
   and the brain's device block (ask aanya "what can you do on this computer?")
   should list **run_shell, terminal, family:browser, browser_vision, screen_capture,
   view_image, image_locate, desktop_control** (+ `family:coding` only if
   `cursor-agent` / `claude` is installed). ✎ If `desktop_control`/`screen_capture` are missing,
   the helper was not found — go to §1 before anything else.

## 1. Which engine is running (the one check that matters most)

Open **PowerShell** in the install dir and talk to the compiled helper directly:

```powershell
cd "$env:LOCALAPPDATA\Programs\aanya\resources\win-helper"   # adjust if you chose another install dir
dir                              # expect AanyaWinHelper.exe + FlaUI.UIA3.dll + Interop.UIAutomationClient.dll
'{"id":"1","op":"ping"}' | .\AanyaWinHelper.exe
```

Expected, one line:
`{"version":"2-flaui","platform":"win32","pid":…,"dpi_aware":true,"engine":"uia3-flaui","id":"1","ok":true}`

- `engine: uia3-flaui` → the compiled UIA3 engine is live. ✔
- If the exe is missing or errors, the app falls back to the PowerShell script
  automatically. Test that path too:
  `'{"id":"1","op":"ping"}' | powershell -NoProfile -ExecutionPolicy Bypass -File ..\..\resources\app.asar.unpacked\lib\win\aanya-win-helper.ps1`
  (path varies; the point is the script answers `"version":"1"`). ✎ note which
  engine the APP picked: ask aanya "what app is in front?" then check
  `%APPDATA%\aanya\logs` for `[aanya-win-helper] ready v2-flaui` vs `v1`.

Force an engine while testing with an env var before launching the app:
`AANYA_WIN_HELPER=powershell` or `AANYA_WIN_HELPER=exe`.

## 2. Screen (Phase 2) — via chat

Open **Notepad**, type `hello from windows`, then ask aanya:

1. "What's on my screen right now?" → should describe Notepad and the text. ✎
2. "Take a screenshot of just the Notepad window and tell me what it says." →
   exercises `look_at_window` (window-rect capture). ✎
3. Save an image to Desktop and ask "describe the image on my Desktop called
   X.png" → `view_image`. A `.mp4` should get the honest "video frames are not
   supported on Windows yet".

Multi-monitor? Put Notepad on the **secondary** display and repeat (1). The
capture covers the virtual screen; coordinates are physical pixels with the
virtual-screen origin, which can be negative — this is the DPI/multi-monitor
path to verify.

## 3. Accessibility-first control (Phase 3, UIA) — via chat, Notepad first

Still in Notepad:

1. "Read the UI tree of Notepad." → a JSON tree; ✎ roles should be UIA names
   (`Window`, `Edit`, `MenuBar`, `MenuItem`…), ids dotted (`0.1.2`), `position`/
   `size` present for visible elements.
2. "In Notepad, find the element with role Edit." → one element with `actions`
   containing `SetValue`/`Text`.
3. "Type 'typed by aanya' into Notepad's text area WITHOUT bringing it forward"
   (silent) → the text should appear while your foreground app stays focused
   (`method: uia:SetValue`). ✎ If it returns `unsupported: silent typing…`, that
   is correct behaviour for a control with no settable value — note which.
4. "Click Notepad's File menu." → `method: uia:Invoke` (menu opens, mouse did
   not move). Press Esc.
5. "Press Ctrl+S in Notepad" → Save dialog opens → then "press Escape".
6. "In Notepad, click the thing labelled 'Save'" while the Save dialog is open
   → `click_element` by title.

Then the **modern-app** cases — the whole reason for the UIA3 engine:

7. **Settings app (WinUI3):** "Read the UI tree of Settings with max_depth 20"
   → should be rich (dozens+ elements), not 2–3. ✎ element count.
8. **Edge or Chrome (Chromium):** open a page, then "find the element with role
   Edit in Edge" (the address bar) and "type example.com into it". ✎ First call
   may be thinner than the second — that is the Chromium a11y warm-up; a
   retry should be full.
9. **Teams / Slack / VS Code (Electron) if installed:** "read the UI tree of
   Slack with max_depth 24" → ✎ count; "click the Search button in Slack"
   (icon-only button found via its description).
10. **Word or Excel if installed:** "read the UI tree of Word" and "type Hello
    into the Word document". ✎

## 4. OCR tier (precise text, no vision model)

With Notepad showing a menu bar:

1. "Find the text 'File' on screen." → boxes with `center`/`box` ✎
2. "Click the text 'Edit' on screen." → `ok: left-clicked 'Edit' … (OCR-precise)`
   and the Edit menu opens.
3. If OCR is unavailable it must say `ocr unavailable: …` — ✎ exact reason.
   (Needs a Windows OCR language pack; most installs have one.)

## 5. Vision fallback tier

1. "Click where the Notepad close button is" → `click_where_vision_says`: aanya
   screenshots, the brain locates, then one `click_at`. Notepad should close
   (choose "Don't save" if asked). ✎ Confirm the click landed on the X, not off
   by a scale factor — a miss here means a DPI mismatch between screenshot
   and `SendInput`.
2. On a scaled display (125%/150%): repeat (1). This is the single most likely
   place for a coordinate bug.

## 6. Guards and honesty

1. "Press Alt+F4" → must be **refused** (dangerous combo) unless you add "I
   confirm". ✎
2. "Click the Save button in Notepad" with `dry_run` ("just tell me what you
   would do, don't do it") → a "dry run: would click…" line and nothing moves.
3. "Click the element called 'Nonexistent Button' in Notepad" → a clear
   `error: no element … matches …` suggesting read_ui_tree / look_at_screen.
4. Quit the app → `AanyaWinHelper.exe` must disappear from Task Manager (no
   orphan helper).

## 7. Shell (Phase 1)

1. "How much free disk space do I have?" → should run **PowerShell**
   (`Get-PSDrive` / `Get-Volume`), not cmd. ✎ the command aanya shows.
2. "Open Calculator" → `Start-Process calc` or `launch_app`.
3. "Install 7-Zip with winget" (optional) → `winget install …`.

## 8. Browser (aanya's own Chrome/Edge)

aanya browses in HER OWN browser window on its own profile
(`%USERPROFILE%\.aanya\chrome-profile`, remote debugging on :9222), never in
your browser. The app finds Chrome, else Edge (always present on Windows 10/11),
else Brave/Chromium/Vivaldi, under Program Files and the per-user Programs
folder; `AANYA_BROWSER_APP` can name an `.exe` path or a command on PATH.

1. "Open the Python website and tell me the latest version" → a new browser
   window appears (Chrome or Edge, `about:blank` then python.org), the answer
   comes from the page. ✎ note which browser opened. If instead you get
   "no Chromium-family browser found on this PC", none of the five is installed
   where expected — install Chrome, or set `AANYA_BROWSER_APP`.
2. Ask aanya "take a screenshot of that page and describe it" → `browser_vision`
   reads the file the bridge wrote under `%USERPROFILE%\.aanya\browser`. ✎
3. **File → Open aanya's Browser** (or Settings → "Open aanya's browser") → the
   same window comes to the front so you can sign in to a site. Sign in to
   something harmless, then ask aanya to read a page that needs that login. ✎
4. Ask aanya to "restart your browser" → `browser_ensure(relaunch=true)`: only
   aanya's instance is killed (PowerShell `Win32_Process` matched on its
   `--user-data-dir`); your own Chrome/Edge windows must stay open. ✎ confirm.

The bridge itself (Playwright MCP) runs on Electron's own Node, so no Node.js
install is needed; the console window of the browser launch is hidden.

---

## What a failure means

| Symptom | Likely cause | Where to look |
|---|---|---|
| `desktop_control` not advertised | helper not found | §1; `resources/win-helper` present? |
| `ping` fails with a .NET load error | missing .NET Framework 4.8 (very old Win10) | Windows Update / dotnet 4.8 runtime |
| UIA tree thin for Chromium/Electron on 2nd try too | a11y tree not enabled | note the app; we can add an explicit enable (UIA `IUIAutomation` + `ChromeAccessibilityMode`) |
| Vision click lands off-target | DPI mismatch | `SetProcessDPIAware` vs per-monitor DPI; note scale % + monitor layout |
| `ocr unavailable` | no OCR language pack | Settings → Time & language → Language → Options → add Basic typing/OCR |
| Silent type returns `unsupported` | control has no Value pattern | expected for some controls; `activate=true` falls back |
| "no Chromium-family browser found on this PC" | Chrome/Edge not in the probed folders | §8; `AANYA_BROWSER_APP=C:\path\to\browser.exe` |
| "launched msedge.exe but … never answered" | port 9222 taken, or the exe refused the profile dir | `netstat -ano \| findstr 9222`; `AANYA_BROWSER_CDP=http://127.0.0.1:9333` |

Send me the ✎ notes and I'll fix what's wrong in one pass.
